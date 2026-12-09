"""Module 2a: explainable application grading. Deterministic rules first; only free text may use an LLM."""
from __future__ import annotations

import re

from .. import config
from ..adapters import llm

FIELD_ALIASES = {
    "business_type": ["business_type", "business type", "businesstype", "what type of business", "niche", "industry"],
    "monthly_revenue": ["monthly_revenue", "monthly revenue", "revenue", "current monthly revenue", "business revenue"],
    "budget": ["budget", "investment", "investment_budget", "how much can you invest", "available to invest"],
    "timeline": ["timeline", "urgency", "how soon", "when do you want to start", "start date"],
    "decision_maker": ["decision_maker", "decision maker", "are you the decision maker", "decision-maker"],
    "problem": ["problem", "biggest challenge", "challenge", "what is holding you back", "stated problem"],
    "goal": ["goal", "desired outcome", "outcome", "what do you want to achieve", "90 day goal"],
}
BUSINESS_TYPES = {
    "coaching": ["coach"], "consulting": ["consult"], "agency": ["agency", "smma", "marketing firm"],
    "ecommerce": ["ecom", "e-com", "shopify", "amazon", "dtc", "store"], "saas": ["saas", "software", "app"],
    "local_service": ["local", "clinic", "gym", "dental", "plumb", "roof", "salon", "contractor"],
    "student": ["student"], "unemployed": ["unemployed", "no job"], "none": ["none", "no business", "don't have a business"],
}
TIMELINES = [("asap", ["asap", "now", "immediately", "this week", "right away", "today"]),
             ("30_days", ["30", "month", "few weeks", "soon"]),
             ("90_days", ["90", "quarter", "3 months", "few months"]),
             ("exploring", ["explor", "not sure", "research", "someday", "just looking", "no rush"])]


def parse_amount(value) -> float | None:
    """'$25k-50k/mo' -> 25000 (lower bound). '50,000' -> 50000. None when there is no number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).lower().replace(",", "")
    match = re.search(r"(\d+(?:\.\d+)?)\s*(k|m|thousand|million)?", text)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2) or ""
    if unit in ("k", "thousand"):
        number *= 1_000
    elif unit in ("m", "million"):
        number *= 1_000_000
    return number


def normalise(raw: dict) -> dict:
    """Map whatever keys the form used onto the canonical answer fields. Unknown keys are kept under 'extra'."""
    lowered = {re.sub(r"[\s_\-?]+", " ", str(k)).strip().lower(): v for k, v in (raw or {}).items()}
    out: dict = {}
    used = set()
    for field, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            key = re.sub(r"[\s_\-?]+", " ", alias).strip().lower()
            if key in lowered and lowered[key] not in (None, ""):
                out[field] = lowered[key]
                used.add(key)
                break
    for field in ("monthly_revenue", "budget"):
        if field in out:
            amount = parse_amount(out[field])
            out[field] = amount
            if amount is None:
                out.pop(field)
    if "business_type" in out:
        text = str(out["business_type"]).strip().lower()
        out["business_type_raw"] = str(out["business_type"])
        out["business_type"] = next((k for k, needles in BUSINESS_TYPES.items()
                                     if text == k or any(n in text for n in needles)), "other")
    if "timeline" in out:
        text = str(out["timeline"]).strip().lower()
        out["timeline"] = next((k for k, needles in TIMELINES if text == k or any(n in text for n in needles)), None)
        if out["timeline"] is None:
            out.pop("timeline")
    if "decision_maker" in out:
        text = str(out["decision_maker"]).strip().lower()
        if text in ("yes", "y", "true", "1", "i am", "me") or text.startswith("yes"):
            out["decision_maker"] = "yes"
        elif any(w in text for w in ("partner", "spouse", "wife", "husband", "shared", "co-founder", "board", "together")):
            out["decision_maker"] = "shared"
        elif text in ("no", "n", "false", "0") or text.startswith("no"):
            out["decision_maker"] = "no"
        else:
            out.pop("decision_maker")
    for field in ("problem", "goal"):
        if field in out:
            out[field] = str(out[field]).strip()
    return out


def _score_free_text(spec: dict, answers: dict) -> tuple[float, str, list[str]]:
    text = " ".join(str(answers.get(f, "")) for f in spec["fields"]).strip()
    if not text:
        return 0.0, "No free-text answer was given.", []
    lowered = text.lower()
    score, reasons = float(spec.get("base", 30)), []
    for signal in spec["signals"]:
        hit = None
        if "min_words" in signal and len(lowered.split()) >= signal["min_words"]:
            hit = f"{len(lowered.split())} words"
        elif "pattern" in signal:
            m = re.search(signal["pattern"], lowered)
            if m and re.search(r"\d", m.group(0)):
                hit = f"“{m.group(0).strip()}”"
        elif "keywords" in signal:
            found = next((k for k in signal["keywords"] if k in lowered), None)
            if found:
                hit = f"“{found}”"
        if hit:
            score += signal["points"]
            reasons.append(f"{signal['reason']} ({hit}, {signal['points']:+d})")
    score = max(0.0, min(100.0, score))
    return score, "; ".join(reasons) or "No positive or negative signals found; base score applied.", reasons


def grade(raw_answers: dict, use_llm: bool = True) -> dict:
    """Grade one application. Returns score, grade, per-criterion scores with reasons, missing info and next action."""
    rules = config.load("grading")
    answers = normalise(raw_answers)
    missing = [f for f in rules["required_fields"] if answers.get(f) in (None, "")]
    model_version = "rules-only"
    criteria = []
    total_weight = sum(c["weight"] for c in rules["criteria"].values())
    points_total = 0.0
    for key, spec in rules["criteria"].items():
        field = spec.get("field")
        value = answers.get(field) if field else None
        if spec["type"] == "bands":
            if value is None:
                score, reason = 0.0, "Not answered, so no points are given."
            else:
                band = next(b for b in spec["bands"] if value >= b["min"])
                score, reason = float(band["score"]), f"${value:,.0f} falls in the “from ${band['min']:,}” band."
        elif spec["type"] == "map":
            if value is None:
                score, reason = 0.0, "Not answered, so no points are given."
            else:
                score = float(spec["map"].get(str(value), spec["map"].get("other", 0)))
                reason = f"Answer “{answers.get(field + '_raw', value)}” is mapped to {score:.0f}/100 by the rules."
        else:
            score, reason, _ = _score_free_text(spec, answers)
            value = " / ".join(str(answers.get(f, "")) for f in spec["fields"] if answers.get(f))
            if use_llm and value:
                judged = llm.get().score_free_text(value)
                if judged:
                    score, reason, model_version = judged["score"], judged["reason"], judged["model"]
                else:
                    model_version = llm.get().label
        points = round(score * spec["weight"] / total_weight, 1)
        points_total += points
        criteria.append({"key": key, "label": spec["label"], "weight": spec["weight"], "answer": value,
                         "score": round(score, 1), "points": points, "reason": reason})
    score = round(points_total, 1)

    disqualifiers = []
    for rule in rules.get("hard_disqualifiers", []):
        value = answers.get(rule["field"])
        if value is None:
            continue
        if (rule["op"] == "lt" and value < rule["value"]) or (rule["op"] == "in" and value in rule["value"]):
            disqualifiers.append({"id": rule["id"], "reason": rule["reason"]})
    contradictions = []
    revenue, budget = answers.get("monthly_revenue"), answers.get("budget")
    if revenue is not None and budget is not None and budget > max(revenue, 1) * 6 and budget >= 5000:
        contradictions.append({"id": "budget_vs_revenue", "reason": next(
            c["reason"] for c in rules["contradictions"] if c["id"] == "budget_vs_revenue")})

    thresholds = rules["thresholds"]
    if disqualifiers:
        grade_letter = "D"
        explanation = "Hard disqualifier: " + " ".join(d["reason"] for d in disqualifiers)
    elif len(missing) >= rules["review_if_missing_at_least"]:
        grade_letter = "Review"
        explanation = (f"{len(missing)} required answers are missing ({', '.join(missing)}), so the application "
                       "is held for human review instead of being graded on a guess.")
    elif contradictions:
        grade_letter = "Review"
        explanation = "Contradictory answers: " + " ".join(c["reason"] for c in contradictions)
    else:
        grade_letter = "A" if score >= thresholds["A"] else "B" if score >= thresholds["B"] else \
            "C" if score >= thresholds["C"] else "D"
        strongest = max(criteria, key=lambda c: c["points"])
        weakest = min(criteria, key=lambda c: c["score"])
        bar = {"A": f"at or above the A threshold of {thresholds['A']}", "B": f"at or above the B threshold of {thresholds['B']}",
               "C": f"at or above the C threshold of {thresholds['C']}", "D": f"below the C threshold of {thresholds['C']}"}
        explanation = f"Score {score:.1f}/100, {bar[grade_letter]}."
        if weakest["score"] < strongest["score"]:
            explanation += (f" Strongest: {strongest['label']} ({strongest['score']:.0f}/100). "
                            f"Weakest: {weakest['label']} ({weakest['score']:.0f}/100).")
        else:
            explanation += " Every criterion scored the same."
        if missing:
            explanation += f" Missing: {', '.join(missing)} (scored as zero)."
    return {
        "score": score, "grade": grade_letter, "criteria": criteria, "explanation": explanation,
        "missing": missing, "disqualifiers": disqualifiers, "contradictions": contradictions,
        "next_action": rules["next_actions"][grade_letter], "answers": answers,
        "rule_version": rules["version"], "model_version": model_version,
    }
