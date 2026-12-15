"""STIX kill_chain_phases accepts FortiSOAR's plain-string entries."""

from pyfsr.models._taxii import TaxiiObjectsEnvelope


def test_string_kill_chain_phases_are_coerced():
    env = TaxiiObjectsEnvelope.model_validate(
        {
            "totalItems": 1,
            "objects": [
                {
                    "type": "indicator",
                    "id": "indicator--00000000-0000-4000-8000-000000000001",
                    "pattern": "[ipv4-addr:value = '203.0.113.5']",
                    "kill_chain_phases": ["Exploitation"],
                }
            ],
        }
    )
    phases = env.objects[0].kill_chain_phases
    assert phases == [{"kill_chain_name": "unknown", "phase_name": "Exploitation"}]


def test_dict_and_bare_string_kill_chain_phases():
    env = TaxiiObjectsEnvelope.model_validate(
        {
            "objects": [
                {
                    "type": "attack-pattern",
                    "id": "attack-pattern--00000000-0000-4000-8000-000000000002",
                    "kill_chain_phases": "Delivery",
                },
                {
                    "type": "malware",
                    "id": "malware--00000000-0000-4000-8000-000000000003",
                    "kill_chain_phases": [{"kill_chain_name": "lockheed", "phase_name": "c2"}],
                },
            ]
        }
    )
    assert env.objects[0].kill_chain_phases[0]["phase_name"] == "Delivery"
    assert env.objects[1].kill_chain_phases[0]["kill_chain_name"] == "lockheed"
