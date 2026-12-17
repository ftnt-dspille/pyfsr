"""By-name lookups on api_keys and system_queries send the server filter."""

from unittest.mock import MagicMock

from pyfsr.api.api_keys import ApiKeysAPI
from pyfsr.api.system_queries import SystemQueriesAPI


def test_api_key_get_or_create_filters_by_name():
    client = MagicMock()
    client.get.return_value = {"hydra:member": [{"name": "k1", "uuid": "u1", "userId": "x"}]}
    api = ApiKeysAPI(client)
    key, created = api.get_or_create(name="k1", user_uuid="x")
    assert not created and key["name"] == "k1"
    assert client.get.call_args.kwargs["params"] == {"name": "k1"}


def test_system_query_find_by_name_filters_on_server():
    client = MagicMock()
    client.get.return_value = {"hydra:member": [{"name": "DS", "uuid": "q1", "module": "alerts"}]}
    api = SystemQueriesAPI(client)
    assert api.find_by_name("DS").uuid == "q1"
    assert client.get.call_args.kwargs["params"]["name"] == "DS"
    assert api.find_by_name("DS", module="indicators") is None


def test_configuration_row_reads_one_record_by_id():
    from pyfsr.api.connectors import ConnectorsAPI

    client = MagicMock()
    client.get.return_value = {"id": 7, "config_id": "c-1", "name": "Edge", "connector": 3, "config": {}}
    row = ConnectorsAPI(client)._configuration_row("c-1", None)
    assert row.config_id == "c-1"
    assert client.get.call_count == 1


def test_configuration_row_unknown_id_falls_back_to_the_listing():
    from pyfsr.api.connectors import ConnectorsAPI

    client = MagicMock()
    client.get.side_effect = [{"name": "", "config": {}}, {"status": "Success", "totalItems": 0, "data": []}]
    assert ConnectorsAPI(client)._configuration_row("c-9", None) is None
    assert client.get.call_count == 2
