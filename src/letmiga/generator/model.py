"""Records as they appear in the export. Money is integer pence. Dates are date."""

from dataclasses import dataclass, field
from datetime import date

from .addresses import Address


@dataclass
class Landlord:
    ref: str
    kind: str                    # person | company
    name: str
    email: str
    phone: str
    bank: str                    # "20-45-77 43112356"
    address: str = ""
    postcode: str = ""
    company_number: str = ""
    company_status: str = ""     # export value, companies only
    true_ref: str = ""           # identity: ref of the true record


@dataclass
class Property:
    ref: str
    landlord_ref: str
    addr: Address                # canonical address
    epc_valid_until: date | None
    true_ref: str = ""
    # export spelling of the address parts (noise or planted variants)
    unit: str = ""
    building: str = ""
    street: str = ""
    area: str = ""
    town: str = ""
    postcode: str = ""


@dataclass
class Tenancy:
    ref: str
    property_ref: str
    status: str                  # export status: current | ended
    true_status: str
    start: date
    end: date
    rent_monthly: int            # pence
    deposit_agreed: int | None   # pence

    @property
    def due_day(self) -> int:
        return min(self.start.day, 28)


@dataclass
class Tenant:
    ref: str
    tenancy_ref: str
    name: str
    email: str
    phone: str
    is_lead: bool
    cell_partner: str = ""       # ref of a partner written into this row by 'cell' formats


@dataclass
class Deposit:
    ref: str
    tenancy_ref: str
    amount: int                  # pence
    scheme: str
    registration_no: str
    held_by: str                 # agent | scheme


@dataclass
class Entry:
    ref: str
    entry_date: date
    tenancy_ref: str
    landlord_ref: str
    entry_type: str
    amount: int                  # pence, signed: receipts positive
    description: str


@dataclass
class Balance:
    account: str
    statement_date: date
    closing_balance: int         # pence


@dataclass
class ClientBalance:
    """One line of the old system's client ledger report: what it holds for a landlord."""
    landlord_ref: str
    statement_date: date
    balance: int                 # pence


@dataclass
class Dataset:
    landlords: list[Landlord]
    properties: list[Property]
    tenancies: list[Tenancy]
    tenants: list[Tenant]
    deposits: list[Deposit]
    ledger: dict[str, list[Entry]]          # package -> entries
    balances: dict[str, list[Balance]]      # package -> balances
    notes: dict[str, str]                   # file name -> text
    registry: dict
    answers: dict = field(default_factory=dict)
    client_balances: dict[str, list[ClientBalance]] = field(default_factory=dict)  # package -> report
