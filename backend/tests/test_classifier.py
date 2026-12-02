"""Pure two-probe grading rules, exercised without a database."""
from datetime import date

from domain.classifier import train_and_grade
from domain.contracts import CupClass, ReferenceIn
from domain.demo_probes import CENTERS, DEMO_BLEND, DEMO_ROASTER, probe
from domain.features import extract


def _archive():
    """Three complete days, all three cup classes, two references each (18 rows)."""
    rows = []
    for day_number in (23, 24, 25):
        day = date(2026, 11, day_number)
        for number, label in enumerate(CupClass, start=1):
            for replicate in (1, 2):
                code = f"REF-{day_number}-{number}{replicate}"
                body = ReferenceIn(
                    reference_code=code, blend_code=DEMO_BLEND, roaster=DEMO_ROASTER,
                    roast_day=day, cup_class=label, **probe(label, f"{code.lower()}.csv"),
                )
                rows.append({
                    "reference_code": body.reference_code,
                    "roast_day": day,
                    "cup_class": label.value,
                    **{key: value for key, value in zip(
                        ("drop_seconds", "drop_celsius", "development_percent",
                         "final_rise_celsius_per_min", "mean_exhaust_celsius"),
                        extract(body).row(),
                    )},
                })
    return rows


def _features(center):
    drop, temperature, crack, rise, exhaust = center
    body = ReferenceIn(
        reference_code="PROBE-1", blend_code=DEMO_BLEND, roaster=DEMO_ROASTER,
        roast_day=date(2026, 11, 30), cup_class=CupClass.BALANCED,
        **probe_body(drop, temperature, crack, rise, exhaust, "probe.csv"),
    )
    return extract(body)


def probe_body(drop, temperature, crack, rise, exhaust, filename):
    final_interval = min(20, drop - crack - 1)
    return {
        "probe_file": filename,
        "first_crack_seconds": crack,
        "points": [
            {"seconds": 0, "bean_celsius": 143.2, "exhaust_celsius": 185.0},
            {"seconds": 72, "bean_celsius": 87.0, "exhaust_celsius": 160.0},
            {"seconds": 270, "bean_celsius": 148.0, "exhaust_celsius": exhaust - 6},
            {"seconds": crack, "bean_celsius": round(temperature - 11.0, 2), "exhaust_celsius": exhaust - 2},
            {"seconds": drop - final_interval,
             "bean_celsius": round(temperature - rise * final_interval / 60, 2), "exhaust_celsius": exhaust},
            {"seconds": drop, "bean_celsius": temperature, "exhaust_celsius": exhaust + 2},
        ],
    }


def test_single_probe_keeps_a_class_and_confidence():
    result = train_and_grade(_archive(), [_features(CENTERS[CupClass.BALANCED])])
    assert result["predicted_class"] == CupClass.BALANCED.value
    assert result["review_required"] is False
    assert 0.0 < result["confidence"] <= 1.0
    assert len(result["evidence"]["probes"]) == 1


def test_two_agreeing_probes_seal_at_lower_confidence():
    strong = _features(CENTERS[CupClass.BALANCED])
    weak = _features(_edge_balanced())
    result = train_and_grade(_archive(), [strong, weak])
    probes = result["evidence"]["probes"]
    assert {probe["predicted_class"] for probe in probes} == {CupClass.BALANCED.value}
    assert result["predicted_class"] == CupClass.BALANCED.value
    assert result["review_required"] is False
    assert result["confidence"] == min(probe["confidence"] for probe in probes)


def test_disagreeing_probes_wait_for_review():
    result = train_and_grade(_archive(), [_features(CENTERS[CupClass.BALANCED]),
                                          _features(CENTERS[CupClass.OVER])])
    assert result["predicted_class"] is None
    assert result["confidence"] is None
    assert result["review_required"] is True
    classes = {probe["predicted_class"] for probe in result["evidence"]["probes"]}
    assert len(classes) == 2


def test_both_probes_share_one_model_and_validation():
    result = train_and_grade(_archive(), [_features(CENTERS[CupClass.BALANCED]),
                                          _features(CENTERS[CupClass.BALANCED])])
    assert len(result["evidence"]["probes"]) == 2
    # One validation run, one reference fingerprint, one feature-importance vector.
    assert len(result["evidence"]["validation"]) == 3
    assert result["evidence"]["reference_sha256"]
    assert set(result["evidence"]["feature_importance"])


def _edge_balanced():
    """A balanced curve near the upper boundary: balanced, but not with certainty."""
    return (680, 200.0, 520, 6.0, 200.0)
