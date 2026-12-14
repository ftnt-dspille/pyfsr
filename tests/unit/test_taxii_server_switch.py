from types import SimpleNamespace

from pyfsr.api.taxii import TaxiiAPI


class _Settings:
    def __init__(self, enabled):
        self.pv = {"status": {"enabled": enabled}}
        self.patches = []

    def get_named(self, name):
        assert name == "TAXII Server Details"
        return SimpleNamespace(public_values=self.pv)

    def update_named(self, name, patch):
        self.patches.append(patch)
        self.pv = {"status": dict(self.pv["status"], **patch["status"])}


def _api(enabled):
    s = _Settings(enabled)
    return TaxiiAPI(SimpleNamespace(system_settings=s)), s


def test_switch_on_writes_and_reads_back():
    api, s = _api(False)
    assert api.set_server_enabled(True) is True
    assert s.patches == [{"status": {"enabled": True}}]


def test_switch_is_a_no_op_when_already_on():
    api, s = _api(True)
    assert api.set_server_enabled(True) is True and s.patches == []


def test_settings_model_accepts_null_private_values():
    from pyfsr.models import SystemSettings

    rec = SystemSettings.model_validate(
        {"name": "TAXII Server Details", "publicValues": {"status": {"enabled": True}}, "privateValues": None}
    )
    assert rec.private_values == {} and rec.public_values["status"]["enabled"] is True
