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
EPC_URL = "https://epc.opendatacommunities.org/api/v1/domestic/search?postcode={postcode}&size=100"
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
        status, data = get(EPC_URL.format(postcode=urllib.parse.quote(postcode)), f"Basic {epc_token}")
        if status != 200:
            raise Unavailable(f"EPC register HTTP {status}")
        return [{k.replace("-", "_"): v for k, v in row.items()} for row in data.get("rows", [])]

    return Registry("live", "live", company, epc)
