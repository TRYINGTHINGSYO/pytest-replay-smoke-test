from demo import discount

def test_large_order():
    assert discount(100) == 10
