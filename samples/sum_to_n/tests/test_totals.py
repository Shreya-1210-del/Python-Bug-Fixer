from totals import sum_to_n


def test_small():
    assert sum_to_n(4) == 10


def test_one():
    assert sum_to_n(1) == 1


def test_zero():
    assert sum_to_n(0) == 0


def test_hundred():
    assert sum_to_n(100) == 5050
