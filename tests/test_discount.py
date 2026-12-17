from demo import discount

def test_large_order():
    assert discount(100) == 10

def test_small_order():
    assert discount(9) == 0
