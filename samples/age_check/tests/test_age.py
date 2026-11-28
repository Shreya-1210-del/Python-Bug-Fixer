from age_check import can_vote


def test_exactly_18():
    assert can_vote(18) is True


def test_minor():
    assert can_vote(17) is False


def test_adult():
    assert can_vote(40) is True
