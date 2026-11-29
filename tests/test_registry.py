"""External registers. SPEC §5 registry_check (replay and live), §7 Registry silent,
§11 #11 EPC expired, #12 company dissolved. Offline: live mode is tested with a fake opener."""

import io
import json
import urllib.error
from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator, registry, rules
from letmiga.checks import company_findings, epc_findings, epc_valid_until
from letmiga.generator.cli import main as generate
from letmiga.investigate import rules_identity

NOW = "2026-11-28T12:00:00+00:00"
AS_OF = "2026-11-20"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"

REPLAY = {
    "companies_house": {
        "01234567": {"company_number": "01234567", "company_name": "ACME LETS LTD", "company_status": "active"},
        "07654321": {"company_number": "07654321", "company_name": "GONE LTD", "company_status": "dissolved",
                     "date_of_cessation": "2025-06-17"}},
    "epc": [
        {"postcode": "BS1 1AA", "address1": "FLAT 2, 19", "address2": "HIGH STREET", "lodgement_date": "2015-03-14",
         "valid_until": "2025-03-14"},
        {"postcode": "BS1 1AA", "address1": "FLAT 3, 19", "address2": "HIGH STREET", "lodgement_date": "2020-01-01",
         "valid_until": "2030-01-01"},
        {"postcode": "BS1 1AA", "address1": "FLAT 4, 19", "address2": "HIGH STREET", "lodgement_date": "2014-01-01"},
    ]}


@pytest.fixture
def reg(tmp_path):
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(REPLAY))
    return registry.replay(p)


def LL(i, number, kind="company"):
    return {"id": i, "kind": kind, "company_number": number}


def PP(i, unit, export_until):
    return {"id": i, "unit": unit, "building_no": "19", "street": "High Street", "postcode": "bs1 1aa",
            "epc_valid_until": export_until}


# --- companies --------------------------------------------------------------------------

def test_dissolved_company_is_flagged(reg):
    [f] = company_findings([LL("L-1", "1234567"), LL("L-2", "07654321")], reg)  # 1234567 pads to 01234567: active
    assert f.case_type == "company_not_active" and f.records == ["landlords:L-2"]
    assert "dissolved since 2025-06-17" in f.conflicts[0]
    assert [(e.kind, e.ref) for e in f.evidence] == [("registry", "companies_house:07654321")]
    body = rules_identity(f, {})
    assert body["action"] == "flag" and rules.identity_problems(body, f) == []


def test_company_not_on_the_register_is_flagged(reg):
    [f] = company_findings([LL("L-1", "99999999")], reg)
    assert f.case_type == "company_not_found"


def test_a_company_number_without_a_kind_is_still_looked_up(reg):
    [f] = company_findings([LL("L-1", "07654321", kind=None)], reg)
    assert f.case_type == "company_not_active"


def test_people_and_companies_without_a_number_are_not_looked_up(reg):
    assert company_findings([LL("L-1", "07654321", kind="person"), LL("L-2", None)], reg) == []


# --- EPC --------------------------------------------------------------------------------

def test_expired_in_the_register_while_the_export_says_valid_is_a_top_risk(reg):
    [f] = epc_findings([PP("P-2", "Flat 2", "2027-03-14"), PP("P-3", "Flat 3", "2030-01-01")], reg, AS_OF)
    assert f.case_type == "epc_expired" and f.records == ["properties:P-2"]
    assert f.details["risk"] == "top" and f.conflicts[0].startswith("TOP RISK")
    assert "export says valid until 2027-03-14" in f.conflicts[0]


def test_epc_without_an_expiry_lasts_ten_years_from_lodgement(reg):
    assert epc_valid_until({"lodgement_date": "2014-01-01"}) == "2024-01-01"
    assert epc_valid_until({"lodgement_date": "2016-02-29"}) == "2026-02-28"
    [f] = epc_findings([PP("P-4", "Flat 4", None)], reg, AS_OF)
    assert f.details["register_until"] == "2024-01-01"


def test_property_without_a_certificate_is_not_flagged(reg):
    assert epc_findings([PP("P-9", "Flat 9", "2030-01-01")], reg, AS_OF) == []


# --- SPEC §7 Registry silent ------------------------------------------------------------

def test_missing_replay_file_means_the_register_is_silent_and_every_check_is_flagged(tmp_path):
    silent = registry.replay(tmp_path / "nope.json")
    [c] = company_findings([LL("L-1", "07654321")], silent)
    [e] = epc_findings([PP("P-2", "Flat 2", "2027-03-14")], silent, AS_OF)
    assert c.case_type == e.case_type == "registry_silent"
    assert "did not answer" in c.conflicts[0] and "did not answer" in e.conflicts[0]
    assert rules_identity(c, {})["action"] == "flag"


# --- live mode, with a fake network -----------------------------------------------------

class FakeHTTP:
    def __init__(self, answers):
        self.answers, self.urls, self.auth = answers, [], []

    def __call__(self, req, timeout):
        self.urls.append(req.full_url)
        self.auth.append(req.headers.get("Authorization"))
        status, body = self.answers.pop(0)
        if isinstance(status, Exception):
            raise status
        if status != 200:
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(b""))

        class R:
            def __init__(s):
                s.status = 200

            def read(s):
                return json.dumps(body).encode()

            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False
        return R()


ENV = {"COMPANIES_HOUSE_API_KEY": "ch-test-key-0000", "EPC_API_TOKEN": "ZXBjLXRlc3Q="}


def test_live_companies_house():
    http = FakeHTTP([(200, {"company_status": "dissolved"}), (404, {}), (500, {})])
    live = registry.live(ENV, opener=http)
    assert live.company("07654321")["company_status"] == "dissolved"
    assert live.company("00000000") is None
    with pytest.raises(registry.Unavailable, match="HTTP 500"):
        live.company("07654321")
    assert http.urls[0].endswith("/company/07654321") and http.auth[0].startswith("Basic ")


def test_live_epc_rows_are_read_and_network_failure_is_silence():
    """The 2026 API (get-energy-performance-data): Bearer token, `data` list, camel-case fields."""
    row = {"certificateNumber": "0123-4567", "addressLine1": "Flat 24", "addressLine2": "Raphael Court",
           "addressLine3": None, "addressLine4": None, "postcode": "BS1 6FF", "postTown": "BRISTOL",
           "registrationDate": "2016-01-08", "currentEnergyEfficiencyBand": "D", "uprn": 112517}
    http = FakeHTTP([(200, {"data": [row], "pagination": {"totalRecords": 1}}), (404, {}),
                     (urllib.error.URLError("down"), None)])
    live = registry.live(ENV, opener=http)
    assert live.epc("BS1 6FF") == [{"address1": "Flat 24", "address2": "Raphael Court", "postcode": "BS1 6FF",
                                    "posttown": "BRISTOL", "lodgement_date": "2016-01-08",
                                    "current_energy_rating": "D", "uprn": "112517", "certificate_number": "0123-4567"}]
    assert http.urls[0].startswith("https://api.get-energy-performance-data.communities.gov.uk/api/domestic/search")
    assert "postcode=BS1+6FF" in http.urls[0] and http.auth[0].startswith("Bearer ")
    assert live.epc("BS1 9ZZ") == []                       # 404: the register has no certificate there
    with pytest.raises(registry.Unavailable):
        live.epc("BS1 1AA")


def test_an_epc_from_the_new_api_expires_ten_years_after_registration():
    from letmiga.checks import epc_valid_until
    assert epc_valid_until({"lodgement_date": "2016-01-08"}) == "2026-01-08"


def test_live_without_keys_is_silence_not_a_guess():
    live = registry.live({})
    with pytest.raises(registry.Unavailable, match="not set"):
        live.company("07654321")
    with pytest.raises(registry.Unavailable, match="not set"):
        live.epc("BS1 1AA")


# --- package A, replay ------------------------------------------------------------------

@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def test_package_a_finds_the_dissolved_company_and_the_expired_epc_and_nothing_else(generated):
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  registry=registry.replay(generated / "registry.json"))
    got = {c: s for _, c, s in res.cases if c in ("company_not_active", "company_not_found", "epc_expired",
                                                  "registry_silent")}
    assert got == {"company_not_active": "flagged", "epc_expired": "flagged"}
    # nothing about either is changed; both go to a person
    reasons = [r for (r,) in con.execute("SELECT review_reason FROM stg_properties WHERE review_status = 'flagged'")]
    assert any("TOP RISK" in r for r in reasons)


def test_a_company_number_that_names_another_company_is_its_own_case():
    """Decided 2026-11-29 (live run): numbers of the export named other companies on the register,
    and the case said "dissolved" about a company that was not ours."""
    from letmiga.checks import company_findings, same_company_name

    class Reg:
        def company(self, n):
            return {"11111111": {"company_name": "WEXCOMBE RENTALS LIMITED", "company_status": "dissolved"},
                    "22222222": {"company_name": "MAGIC BARBER LIMITED", "company_status": "dissolved"},
                    "33333333": {"company_name": "THE QUILLFEATHER LETTINGS COMPANY LTD", "company_status": "active"}}[n]
    lls = [{"id": "L1", "kind": "company", "full_name": "Wexcombe Rentals Ltd", "company_number": "11111111"},
           {"id": "L2", "kind": "company", "full_name": "Tidewell Estates Ltd", "company_number": "22222222"},
           {"id": "L3", "kind": "company", "full_name": "Quillfeather Lettings Limited", "company_number": "33333333"}]
    got = {f.records[0]: f.case_type for f in company_findings(lls, Reg())}
    assert got == {"landlords:L1": "company_not_active", "landlords:L2": "company_number_mismatch"}
    assert same_company_name("Larkspur & Vane Property Co Ltd", "LARKSPUR AND VANE PROPERTY COMPANY LIMITED")
    assert not same_company_name("Tidewell Estates Ltd", "Tidewell Homes Ltd")


def test_auto_mode_goes_live_only_with_both_register_keys():
    """Decided 2026-11-29: our runs check the real registers; a judge with one LLM key replays."""
    from letmiga.registry import pick_mode
    both = {"COMPANIES_HOUSE_API_KEY": "k", "EPC_API_TOKEN": "t"}
    assert pick_mode("auto", both) == ("live", "both register keys are set")
    assert pick_mode("auto", {})[0] == "replay"
    mode, why = pick_mode("auto", {"COMPANIES_HOUSE_API_KEY": "k", "EPC_API_TOKEN": "  "})
    assert mode == "replay" and why == "no EPC_API_TOKEN"     # one key only: the other would be silent
    assert pick_mode("replay", both)[0] == "replay" and pick_mode("live", {})[0] == "live"   # asked for
