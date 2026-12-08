from app.intelligence.score_deal import EXAMPLE, score


def test_example_scores_in_range():
    r = score(EXAMPLE)
    for k in ("deal_score", "opportunity_score", "drop_everything_score"):
        assert 0 <= r[k] <= 100


def test_unverified_cannot_drop_everything():
    o = dict(EXAMPLE, verification_level="advertised", urgency=100)
    assert score(o)["drop_everything_score"] <= 79
