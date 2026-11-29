"""External registers. SPEC §5 registry_check: Companies House and the EPC register.
Two modes: `replay` (default: recorded responses, no key, no network) and `live`.
SPEC §7 Registry silent: a check that is needed but cannot be answered is flagged.
The agent never guesses.

Read-only. Postcodes.io from SPEC §5 is not built: no planted error needs it (cut list).
"""

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

CH_URL = "https://api.company-information.service.gov.uk/company/{number}"
# The EPC register's API (2026). The old epc.opendatacommunities.org API now only redirects to the
# new service's home page. Bearer token from the service's account page (GOV.UK One Login).
EPC_URL = ("https://api.get-energy-performance-data.communities.gov.uk/api/domestic/search"
           "?postcode={postcode}&current_page=1&page_size=5000")
TIMEOUT_S = 20


class Unavailable(Exception):
    """The register could not answer. The caller flags (SPEC §7 Registry silent)."""


@dataclass
class Registry:
    mode: str                                   # 'replay' or 'live'
    source: str                                 # replay file, or 'live'
    company_fn: Callable[[str], dict | None]    # company number -> profile, None if not on the register
    epc_fn: Callable[[str], list[dict]]         # postcode -> certificates there

    def company(self, number: str) -> dict | None:
        return self.company_fn(number)

    def epc(self, postcode: str) -> list[dict]:
        return self.epc_fn(postcode)


def _pc(v: str) -> str:
    return "".join((v or "").split()).upper()


LIVE_KEYS = ("COMPANIES_HOUSE_API_KEY", "EPC_API_TOKEN")


def pick_mode(mode: str, env: dict[str, str]) -> tuple[str, str]:
    """SPEC §5 registry modes. `auto` (the default): the live registers when both keys are set,
    else the recorded answers, so a run with one LLM key still works (SPEC §2). With one key only
    it stays on replay: the other register would be silent for every record it should check.
    Returns (mode, why) for the run's log."""
    if mode in ("live", "replay"):
        return mode, "asked for"
    missing = [k for k in LIVE_KEYS if not (env.get(k) or "").strip()]
    if not missing:
        return "live", "both register keys are set"
    return "replay", "no " + " and no ".join(missing)


def replay(path: Path | str) -> Registry:
    """Recorded register answers (the generator writes them for the synthetic portfolio)."""
    path = Path(path)
    if not path.exists():
        def down(*_):
            raise Unavailable(f"replay file {path} not found")
        return Registry("replay", str(path), down, down)
    data = json.loads(path.read_text(encoding="utf-8"))
    companies = {k.upper(): v for k, v in data.get("companies_house", {}).items()}
    by_pc: dict[str, list[dict]] = {}
    for c in data.get("epc", []):
        by_pc.setdefault(_pc(c.get("postcode")), []).append(c)
    return Registry("replay", str(path), lambda n: companies.get(n.upper()), lambda pc: by_pc.get(_pc(pc), []))


def live(env: dict[str, str], opener=urllib.request.urlopen) -> Registry:
    """The real registers. Keys come from the environment only (rule 5)."""
    ch_key, epc_token = env.get("COMPANIES_HOUSE_API_KEY"), env.get("EPC_API_TOKEN")

    def get(url: str, auth: str | None) -> tuple[int, dict]:
        req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   **({"Authorization": auth} if auth else {})})
        try:
            with opener(req, timeout=TIMEOUT_S) as r:
                body = r.read()
                return r.status, json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            return e.code, {}
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
            raise Unavailable(f"{type(e).__name__}") from e

    def company(number: str) -> dict | None:
        if not ch_key:
            raise Unavailable("COMPANIES_HOUSE_API_KEY not set")
        auth = "Basic " + base64.b64encode(f"{ch_key}:".encode()).decode()
        status, data = get(CH_URL.format(number=urllib.parse.quote(number)), auth)
        if status == 404:
            return None
        if status != 200:
            raise Unavailable(f"Companies House HTTP {status}")
        return data

    def epc(postcode: str) -> list[dict]:
        if not epc_token:
            raise Unavailable("EPC_API_TOKEN not set")
        status, data = get(EPC_URL.format(postcode=urllib.parse.quote_plus(postcode)), f"Bearer {epc_token}")
        if status == 404:  # the register says: no certificate at this postcode
            return []
        if status != 200:
            raise Unavailable(f"EPC register HTTP {status}")
        return [_epc_row(row) for row in data.get("data", [])]

    def _epc_row(row: dict) -> dict:
        """A certificate of the new API in the shape the checks read: the first address line, the
        rest joined, the registration date as the lodgement date. The search gives no expiry; the
        checks take ten years from lodgement (checks.epc_valid_until)."""
        rest = [row.get(f"addressLine{i}") for i in (2, 3, 4)]
        return {"address1": row.get("addressLine1") or "", "address2": ", ".join(x for x in rest if x),
                "postcode": row.get("postcode"), "posttown": row.get("postTown"),
                "lodgement_date": row.get("registrationDate"),
                "current_energy_rating": row.get("currentEnergyEfficiencyBand"),
                "uprn": None if row.get("uprn") is None else str(row["uprn"]),
                "certificate_number": row.get("certificateNumber")}

    return Registry("live", "live", company, epc)
