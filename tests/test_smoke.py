from diffguard import hello


def test_hello_default() -> None:
    assert hello() == "Hello, DiffGuard!"
