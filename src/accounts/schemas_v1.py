from pydantic import BaseModel


class PlanOut(BaseModel):
    key: str
    name: str
    until: int | None
    in_grace: bool


class AccountOut(BaseModel):
    plan: PlanOut
    # The server's public settings, with this account's own limits applied. The app
    # keeps its own upper bounds as well: a compromised server could send anything.
    settings: dict[str, int | bool | str]
