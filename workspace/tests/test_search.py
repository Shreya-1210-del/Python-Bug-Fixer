from buggy_search import binary_search
from utils import is_sorted


def test_empty_list():
    assert binary_search([], 3) == -1


def test_single_element():
    assert binary_search([5], 5) == 0


def test_found():
    assert binary_search([1, 3, 5, 7, 9], 9) == 4


def test_not_found():
    assert binary_search([1, 3, 5], 4) == -1


def test_large_list():
    data = list(range(0, 2000, 2))
    assert is_sorted(data)
    assert binary_search(data, 1998) == 999
