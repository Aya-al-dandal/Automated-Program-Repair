import pytest

from apr.infrastructure.password_hasher import hash_password, verify_password


def test_a_hash_does_not_contain_the_password():
    assert "correct horse" not in hash_password("correct horse battery")


def test_the_right_password_verifies():
    stored = hash_password("correct horse battery")

    assert verify_password("correct horse battery", stored) is True


def test_a_wrong_password_does_not_verify():
    stored = hash_password("correct horse battery")

    assert verify_password("wrong horse battery", stored) is False


def test_the_same_password_gets_a_different_hash_each_time():
    assert hash_password("same-password-1") != hash_password("same-password-1")


@pytest.mark.parametrize(
    "stored",
    ["", "plain", "scrypt$x$y", "md5$1$2$3$4$5", "scrypt$16384$8$1$!!$!!"],
)
def test_a_malformed_stored_hash_never_verifies(stored):
    assert verify_password("anything-at-all", stored) is False


@pytest.mark.parametrize("value", [None, 1, b"bytes"])
def test_a_password_that_is_not_text_is_rejected(value):
    with pytest.raises(TypeError, match="password must be a string"):
        hash_password(value)
