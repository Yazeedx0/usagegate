from contextlib import AsyncExitStack
from importlib import import_module
from pathlib import Path
from uuid import UUID

from pydantic import Field, SecretStr, TypeAdapter

from usagegate_server.admission import Pool
from usagegate_server.auth import Authenticator, Scope
from usagegate_server.backend.agent import MeteredPlanner
from usagegate_server.backend.models import Input
from usagegate_server.db.access import check_budget
from usagegate_server.db.management import tenant

# Optional per-tenant deployment of the guarded OpenAI planner.


class Settings(Input):
    organization: UUID
    server_url: str = Field(pattern=r"^https://")
    credential: SecretStr
    openai_key: SecretStr
    model: str = Field(min_length=1, max_length=128)
    spool_root: Path


async def load(
    path: str, pool: Pool, auth: Authenticator, resources: AsyncExitStack
) -> dict[UUID, MeteredPlanner]:
    try:
        settings = TypeAdapter(list[Settings]).validate_json(Path(path).read_bytes())
    except ValueError:
        raise ValueError("Invalid planner configuration") from None
    result = {}
    for config in settings:
        org = config.organization
        token = config.credential.get_secret_value()
        who = await auth.authenticate(token, Scope.ADMIT)
        who.require(Scope.INGEST)
        if who.org_id != org or not who.subtree or org in result or Scope.ADMIN in who.scopes:
            raise ValueError("Expected dedicated scoped agent credential")
        async with tenant(pool, org) as c:
            await check_budget(c, who.subtree)
        meter = await resources.enter_async_context(
            import_module("usagegate").AsyncClient(
                server_url=config.server_url, api_key=token, spool_dir=config.spool_root / str(org)
            )
        )
        client = await resources.enter_async_context(
            import_module("openai").AsyncOpenAI(
                api_key=config.openai_key.get_secret_value(), max_retries=0
            )
        )
        result[org] = MeteredPlanner(meter, client, "openai", config.model)
    return result
