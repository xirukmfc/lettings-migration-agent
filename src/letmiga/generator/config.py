"""Fixed generator settings. Changing any of these changes the dataset."""

from datetime import date

SEED = 20261127

STATEMENT_DATE = date(2026, 11, 20)   # export date and bank statement date
WINDOW_START = date(2026, 5, 1)       # first day covered by the ledger
PAYOUT_DAY = 28                       # landlords are paid on this day each month
FEE_PERCENT = 10                      # management fee, percent of rent received

# True (deduplicated) sizes. Export row counts are larger because of planted
# duplicates; see SPEC section 10 for the export sizes.
COMPANY_LANDLORDS = 8
PERSON_LANDLORDS = 49                 # + 3 planted duplicate rows = 60 landlord rows
PROPERTY_ROWS = 120
TENANCIES = 110
CURRENT_TENANCIES = 102               # by export status
TENANTS = 150
DEPOSITS = 100

CLIENT_ACCOUNT = "Client Current Account"
