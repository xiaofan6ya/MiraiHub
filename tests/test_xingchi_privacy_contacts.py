"""Contact references should survive masking without a cross-request address book."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from admin.platform.xingchi_privacy import policy


FIRST_PHONE = "138" + "0" * 7 + "1"
SECOND_PHONE = "138" + "0" * 7 + "2"


@pytest.mark.parametrize("mode", ["normal", "strict"])
@pytest.mark.parametrize("kind,one,two", [
    ("EMAIL", "qa1@example.test", "qa2@example.test"),
    ("PHONE", FIRST_PHONE, SECOND_PHONE),
    ("ACCOUNT", "wxid_fixture_a1", "wxid_fixture_b2"),
])
def test_one_ordinal_per_contact_within_the_request(mode, kind, one, two):
    body = {"input": [{"role": "user", "content": f"{one} and {two}"},
                      {"role": "user", "content": f"{two} then {one}"}]}
    safe = policy.prepare(body, mode=mode, cache_scope="thread-demo")
    first = f"[REDACTED_{kind}]"
    second = f"[REDACTED_{kind}_2]"
    assert [item["content"] for item in safe["input"]] == [f"{first} and {second}", f"{second} then {first}"]
    assert one not in json.dumps(safe) and two not in json.dumps(safe)
    assert policy.prepare({"input": two}, mode=mode, cache_scope="thread-demo")["input"] == first
    assert policy.prepare(safe, mode=mode) == safe


def test_json_fields_and_prose_share_the_same_contact_numbers():
    doc = json.dumps({"people": [{"phone_number": SECOND_PHONE}, {"phone_number": FIRST_PHONE}]})
    body = {"input": [{"role": "user", "content": FIRST_PHONE}, {"role": "user", "content": doc}]}
    rows = policy.prepare(body, mode="normal")["input"]
    assert json.loads(rows[1]["content"]) == {"people": [
        {"phone_number": "[REDACTED_PHONE_2]"}, {"phone_number": "[REDACTED_PHONE]"}]}
    assert rows[0]["content"] == "[REDACTED_PHONE]"


def test_distinct_contact_tables_are_isolated_across_concurrent_callers():
    def run(i):
        one = f"test{i}@a.example"
        two = f"test{i}@b.example"
        body = {"input": f"{one} for {two} then {one}"}
        result = policy.prepare(body, mode="strict", cache_scope=f"owner-{i%3}")
        return result["input"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        values = list(pool.map(run, range(96)))
    assert set(values) == {"[REDACTED_EMAIL] for [REDACTED_EMAIL_2] then [REDACTED_EMAIL]"}


def test_basic_mode_and_protocol_fields_still_follow_the_original_contract():
    assert policy.prepare({"input": "qa1@example.test qa2@example.test"}, mode="off")["input"] == (
        "qa1@example.test qa2@example.test")
    with pytest.raises(policy.PrivacyBlocked, match="sensitive_identifier"):
        policy.prepare({"input": "Write summary", "model": "qa1@example.test"}, mode="normal")
    with pytest.raises(policy.PrivacyBlocked, match="credential"):
        policy.prepare({"input": "qa1@example.test password='only-demo-value'"}, mode="off")
