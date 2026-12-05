"""HTTP surface for offline hearing-sheet synchronization and 归铃 signing.

The endpoints expose the same rules as the duty-office brief:

* import a sheet whose rows only carry watch time + 铃况;
* recompute the attribution at the latest known clock-correction revision;
* sign one attribution (freezes its bell slot and promotes it to monitoring);
* arrive a late 校时记录, which recomputes only the unsigned rows while signed
  slots keep their original ownership.
"""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import offline_sync
from domain.contracts import CorrectionArrivalInput, OfflineSheetInput, SignAttributionInput

router = APIRouter(tags=["离线听证单归铃"])


@router.post("/bell-days/{code}/offline-sheets", status_code=201)
def import_offline_sheet(code: str, body: OfflineSheetInput,
                         actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return offline_sync.import_sheet(conn, code, body, actor["username"])


@router.get("/bell-days/{code}/offline-sheets")
def list_offline_sheets(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return {"sheets": offline_sync.list_sheets(conn, code)}


@router.get("/bell-days/{code}/offline-sheets/{sheet_id}")
def get_offline_sheet(code: str, sheet_id: int, _actor=Depends(allow())):
    with transaction() as conn:
        detail = offline_sync.sheet_detail(conn, sheet_id)
        if detail["sheet"]["day_code"] != code:
            from core.errors import DomainError
            raise DomainError(404, "Offline hearing sheet not found for this bell day")
        return detail


@router.post("/bell-days/{code}/offline-sheets/{sheet_id}/reconcile")
def reconcile_offline_sheet(code: str, sheet_id: int,
                            actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        sheet = offline_sync.get_sheet_row(conn, sheet_id)
        if sheet["day_code"] != code:
            from core.errors import DomainError
            raise DomainError(404, "Offline hearing sheet not found for this bell day")
        return offline_sync.reconcile_now(conn, sheet_id, actor["username"])


@router.post("/bell-days/{code}/offline-sheets/{sheet_id}/corrections", status_code=201)
def arrive_clock_correction(code: str, sheet_id: int, body: CorrectionArrivalInput,
                            actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        sheet = offline_sync.get_sheet_row(conn, sheet_id)
        if sheet["day_code"] != code:
            from core.errors import DomainError
            raise DomainError(404, "Offline hearing sheet not found for this bell day")
        return offline_sync.arrive_correction(conn, sheet_id, body, actor["username"])


@router.post("/bell-days/{code}/offline-attributions/{attribution_id}/sign", status_code=201)
def sign_offline_attribution(code: str, attribution_id: int, body: SignAttributionInput,
                             actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        detail = offline_sync.sign_attribution(conn, attribution_id, body, actor["username"])
        if detail["sheet"]["day_code"] != code:
            from core.errors import DomainError
            raise DomainError(404, "Offline attribution not found for this bell day")
        return detail
