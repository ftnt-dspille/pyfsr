"""pyfsr api find: the offline method search agents use before writing HTTP by hand."""

from pyfsr.api_index import find, index


def test_index_covers_client_groups():
    groups = {m.group for m in index()}
    assert {"api_keys", "playbooks", "connectors", "users", "agents"} <= groups


def test_find_ranks_the_api_key_create_first():
    assert find("create an api key")[0].path == "fsr.api_keys.create"


def test_find_maps_task_words():
    paths = [m.path for m in find("run a playbook", limit=5)]
    assert "fsr.playbooks.trigger" in paths or "fsr.playbooks.run_and_wait" in paths


def test_find_nothing_for_stopwords_only():
    assert find("how do i") == []
