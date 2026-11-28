"""Our existing data: the generator's seed and the sandbox's read-only view. SPEC §9 Our existing data."""

import json
import re
import threading
import urllib.request

import pytest

from letmiga import keys
from letmiga.generator.ours import build_ours
from letmiga.generator.portfolio import build
from letmiga.sandbox import Store, serve


@pytest.fixture(scope="module")
def made():
    ds = build()
    ours, answer = build_ours(ds)
    return ds, ours, answer["expected"]


def strong(r: dict) -> set[tuple[str, str]]:
    out = {("email", keys.email(r.get("email"))), ("phone", keys.phone(r.get("phone"))),
           ("bank", keys.bank_key(r.get("bank"))), ("company", keys.company_number(r.get("company_number")))}
    return {(k, v) for k, v in out if v}


def incoming_landlord(ds, ref):
    l = next(x for x in ds.landlords if x.ref == ref)
    return {"email": l.email, "phone": l.phone, "bank": l.bank, "company_number": l.company_number,
            "full_name": l.name, "postcode": l.postcode}


def test_same_seed_same_data_and_the_export_is_untouched(made):
    ds, ours, expected = made
    again_ds = build()
    again, answer = build_ours(again_ds)
    assert again == ours and answer["expected"] == expected
    assert "ours" not in ds.answers  # the export's own answers are built without it


def test_every_link_shares_a_strong_key_with_our_record(made):
    ds, ours, expected = made
    mine = {r["id"]: r for t in ours.values() for r in t}
    for e in expected:
        table, ref = e["incoming"].split(":")
        if table != "landlords" or e["expected"] != "link":
            continue
        assert strong(incoming_landlord(ds, ref)) & strong(mine[e["our_ids"][0]]), e["case"]


def test_conflicts_are_real_differences(made):
    ds, ours, expected = made
    mine = {r["id"]: r for t in ours.values() for r in t}
    by_case = {e["case"]: e for e in expected}
    bank = by_case["bank_differs"]
    inc = incoming_landlord(ds, bank["incoming"].split(":")[1])
    assert keys.bank_key(inc["bank"]) != keys.bank_key(mine[bank["our_ids"][0]]["bank"])
    fill = by_case["fill_empty"]
    assert mine[fill["our_ids"][0]]["phone"] == ""
    fmt = by_case["format_only"]
    inc = incoming_landlord(ds, fmt["incoming"].split(":")[1])
    ourp = mine[fmt["our_ids"][0]]["phone"]
    assert ourp != inc["phone"] and keys.phone(ourp) == keys.phone(inc["phone"])


def test_shared_email_hits_two_of_ours_and_look_alike_shares_no_key(made):
    ds, ours, expected = made
    by_case = {e["case"]: e for e in expected}
    shared = by_case["shared_email"]
    email = keys.email(incoming_landlord(ds, shared["incoming"].split(":")[1])["email"])
    assert sorted(r["id"] for r in ours["landlords"] if keys.email(r["email"]) == email) == shared["our_ids"]
    look = by_case["look_alike"]
    inc = incoming_landlord(ds, look["incoming"].split(":")[1])
    mine = next(r for r in ours["landlords"] if r["id"] == look["our_ids"][0])
    assert mine["full_name"].lower() == inc["full_name"].lower() and not strong(inc) & strong(mine)


def test_our_own_clients_never_collide_with_the_export(made):
    ds, ours, expected = made
    planted = {i for e in expected for i in e["our_ids"]}
    theirs = set()
    for l in ds.landlords:
        theirs |= strong({"email": l.email, "phone": l.phone, "bank": l.bank, "company_number": l.company_number})
    for t in ds.tenants:
        theirs |= strong({"email": t.email, "phone": t.phone})
    for table in ("landlords", "tenants"):
        for r in ours[table]:
            if r["id"] not in planted:
                assert not strong(r) & theirs, r


def test_only_numbers_reserved_for_drama(made):
    _, ours, _ = made
    drama = re.compile(r"^(07700900\d{3}|01174960\d{3}|01164960\d{3})$")   # Ofcom numbers for drama
    for table in ("landlords", "tenants"):
        for r in ours[table]:
            assert not r["phone"] or drama.match(keys.phone(r["phone"])), r["phone"]


# --- the sandbox's view of our data -----------------------------------------------------

def test_sandbox_serves_our_data_read_only_with_versions(made):
    _, ours, _ = made
    s = Store()
    assert s.load_ours(ours) == {t: len(v) for t, v in ours.items()}
    status, body = s.handle("GET", "/ours", None, {"table": "landlords"})
    assert status == 200 and len(body["records"]) == len(ours["landlords"])
    assert all(r["version"] == 1 and r["updated_at"] for r in body["records"])
    email = ours["landlords"][0]["email"]
    status, body = s.handle("GET", "/ours", None, {"table": "landlords", "field": "email", "value": email.upper()})
    assert [r["id"] for r in body["records"]] == [ours["landlords"][0]["id"]]
    assert s.handle("GET", "/summary", None)[1]["ours"] == {t: len(v) for t, v in ours.items()}
    assert s.handle("POST", "/ours", {}, None)[0] == 404   # no write path to our data


@pytest.mark.parametrize("query", [{}, {"table": "ledger"}, {"table": "landlords", "field": "email"}])
def test_sandbox_refuses_a_bad_question(query):
    assert Store().handle("GET", "/ours", None, query)[0] == 400


def test_load_refuses_unknown_tables_and_records_without_a_date():
    with pytest.raises(ValueError):
        Store().load_ours({"ledger": []})
    with pytest.raises(ValueError):
        Store().load_ours({"landlords": [{"id": "OL-1"}]})


def test_our_data_over_http(tmp_path, made):
    _, ours, _ = made
    server = serve(0, tmp_path / "sb.db", ours)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/ours?table=tenants&field=id&value=OT-0001"
        with urllib.request.urlopen(url) as r:
            body = json.loads(r.read())
        assert [x["id"] for x in body["records"]] == ["OT-0001"]
    finally:
        server.shutdown()
        server.server_close()


# --- lookup by key: a run never reads our data whole -----------------------------------------

def test_lookup_returns_only_records_holding_an_asked_key(made):
    _, ours, expected = made
    s = Store()
    s.load_ours(ours)
    one = ours["landlords"][0]
    status, body = s.handle("POST", "/ours/lookup", {"table": "landlords",
                                                    "keys": {"email": [keys.email(one["email"]), "nobody@x.example"]}})
    assert status == 200 and [r["id"] for r in body["records"]] == [one["id"]]
    assert body["hits"] == {"email": {keys.email(one["email"]): [one["id"]]}} and body["records"][0]["version"] == 1


def test_lookup_finds_a_shared_key_on_two_of_ours(made):
    _, ours, expected = made
    s = Store()
    s.load_ours(ours)
    shared = next(e for e in expected if e["case"] == "shared_email")
    email = keys.email(next(r for r in ours["landlords"] if r["id"] == shared["our_ids"][0])["email"])
    body = s.handle("POST", "/ours/lookup", {"table": "landlords", "keys": {"email": [email]}})[1]
    assert sorted(r["id"] for r in body["records"]) == shared["our_ids"]


@pytest.mark.parametrize("body", [
    {"table": "ledger", "keys": {}},
    {"table": "landlords", "keys": {"address": ["x"]}},          # landlords are not looked up by address
    {"table": "landlords", "keys": {"email": ["a@b.example"] * 501}},
])
def test_lookup_refuses_a_bad_question(body):
    assert Store().handle("POST", "/ours/lookup", body)[0] == 400


def test_a_value_that_names_too_many_is_not_an_answer():
    s = Store()
    s.load_ours({"landlords": [{"id": f"OL-{i}", "full_name": "John Smith", "updated_at": "2025-01-01"}
                               for i in range(60)]})
    body = s.handle("POST", "/ours/lookup", {"table": "landlords", "keys": {"name": ["john smith"]}})[1]
    assert body["records"] == [] and body["too_many"] == ["name=john smith"]
