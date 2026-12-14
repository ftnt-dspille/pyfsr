import pytest

from pyfsr.api.password_policy import PasswordPolicyAPI


class _AuthConfig:
    """Fake DAS auth config: section -> {key: value}; set() writes the key in its section."""

    def __init__(self, store):
        self.store = store
        self.sets = []

    def get(self, section):
        return dict(self.store[section])

    def set(self, option, value):
        self.sets.append((option, value))
        for values in self.store.values():
            if option in values:
                values[option] = value
                return {"response": "Success"}
        raise AssertionError(f"unknown option {option}")


class _Client:
    def __init__(self):
        self.auth_config = _AuthConfig(
            {
                "PASSWORD": {"history": 10, "min_password_age": 1, "max_reset_attempts": 10, "reset_locktime": 12},
                "CSDATA": {"max_failed": 5, "lock_minutes": 30},
            }
        )


def _api():
    c = _Client()
    return PasswordPolicyAPI(c), c


def test_get_maps_keys_to_typed_fields():
    api, _ = _api()
    p = api.get()
    assert (p.history, p.min_password_age, p.max_reset_attempts, p.reset_locktime) == (10, 1, 10, 12)
    assert (p.max_failed_logins, p.lock_minutes) == (5, 30)


def test_set_writes_only_changed_values_and_reads_back():
    api, c = _api()
    p = api.set(max_failed_logins=6, history=10)
    assert c.auth_config.sets == [("max_failed", 6)]
    assert p.max_failed_logins == 6 and p.history == 10


def test_set_is_a_no_op_when_already_set():
    api, c = _api()
    api.set(max_failed_logins=5, lock_minutes=30)
    assert c.auth_config.sets == []


def test_set_raises_when_value_does_not_stick():
    api, c = _api()
    c.auth_config.set = lambda option, value: {"response": "Success"}  # server accepts but keeps the old value
    with pytest.raises(RuntimeError, match="max_failed_logins"):
        api.set(max_failed_logins=7)


@pytest.mark.parametrize("bad", [-1, True, "5", 1.5])
def test_set_rejects_non_integers(bad):
    api, c = _api()
    with pytest.raises(ValueError):
        api.set(lock_minutes=bad)
    assert c.auth_config.sets == []


def test_set_needs_a_value():
    api, _ = _api()
    with pytest.raises(ValueError):
        api.set()
