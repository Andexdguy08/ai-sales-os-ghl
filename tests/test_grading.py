from app.modules import grading

STRONG = {"business_type": "Coaching", "monthly_revenue": "$60k/mo", "budget": "10k+", "timeline": "ASAP", "decision_maker": "Yes",
          "problem": "We are stuck at 60k a month and losing 15% of clients to churn; need a sales system now.",
          "goal": "Reach 150k per month this quarter"}


def test_strong_application_is_grade_a_with_explained_criteria():
    result = grading.grade(STRONG)
    assert result["grade"] == "A" and result["score"] >= 80
    assert {c["key"] for c in result["criteria"]} == {"monthly_revenue", "budget", "timeline", "decision_maker", "business_fit", "intent"}
    assert all(c["reason"] for c in result["criteria"])
    assert abs(sum(c["points"] for c in result["criteria"]) - result["score"]) < 0.11
    assert result["rule_version"] and result["model_version"]
    assert result["next_action"].startswith("Priority")


def test_grade_bands_b_c_d():
    b = grading.grade({"business_type": "agency", "monthly_revenue": 15000, "budget": 5000, "timeline": "30 days",
                       "decision_maker": "shared with partner", "problem": "inconsistent lead flow", "goal": "more clients"})
    c = grading.grade({"business_type": "local gym", "monthly_revenue": 6000, "budget": 3000, "timeline": "90 days",
                       "decision_maker": "yes", "problem": "not sure", "goal": "grow"})
    d = grading.grade({"business_type": "other", "monthly_revenue": 1000, "budget": 1200, "timeline": "exploring",
                       "decision_maker": "no", "problem": "just looking", "goal": "maybe"})
    assert (b["grade"], c["grade"], d["grade"]) == ("B", "C", "D")
    assert b["score"] > c["score"] > d["score"]


def test_hard_disqualifier_forces_d_even_with_a_high_score():
    result = grading.grade({**STRONG, "budget": "$500"})
    assert result["grade"] == "D"
    assert result["disqualifiers"][0]["id"] == "no_budget"
    assert "Hard disqualifier" in result["explanation"]


def test_missing_answers_go_to_human_review_not_a_guess():
    result = grading.grade({"business_type": "consulting", "goal": "scale"})
    assert result["grade"] == "Review"
    assert set(result["missing"]) == {"monthly_revenue", "budget", "timeline", "decision_maker"}


def test_one_missing_answer_is_graded_and_reported_missing():
    answers = dict(STRONG)
    answers.pop("timeline")
    result = grading.grade(answers)
    assert result["grade"] in ("A", "B") and result["missing"] == ["timeline"]
    assert next(c for c in result["criteria"] if c["key"] == "timeline")["score"] == 0


def test_contradictory_answers_go_to_review():
    result = grading.grade({"business_type": "saas", "monthly_revenue": 2000, "budget": 25000, "timeline": "asap", "decision_maker": "yes"})
    assert result["grade"] == "Review" and result["contradictions"]


def test_form_labels_and_money_formats_are_normalised():
    answers = grading.normalise({"Business Type": "Shopify store", "Monthly Revenue": "$25k-50k / month", "Budget": "8,000",
                                 "Timeline": "Within 30 days", "Decision Maker": "Me and my business partner"})
    assert answers["business_type"] == "ecommerce" and answers["monthly_revenue"] == 25000 and answers["budget"] == 8000
    assert answers["timeline"] == "30_days" and answers["decision_maker"] == "shared"


def test_changing_thresholds_in_config_changes_the_grade_without_code_changes(config_copy):
    before = grading.grade(STRONG)["grade"]
    path = config_copy / "grading.yaml"
    path.write_text(path.read_text().replace("thresholds: {A: 80, B: 62, C: 40}", "thresholds: {A: 101, B: 62, C: 40}"))
    assert (before, grading.grade(STRONG)["grade"]) == ("A", "B")


def test_grading_is_deterministic():
    assert grading.grade(STRONG) == grading.grade(STRONG)
