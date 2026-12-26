"""Check user-visible release identity against the actual source ASGI app.

No lifespan workers, provider calls or production database operations are run.
The writable paths are redirected before importing the application.
"""
import asyncio
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
ISOLATED = ROOT / "output/integration-1.0.6/verification/identity-data"
ISOLATED.mkdir(parents=True, exist_ok=True)
os.environ["DATA_ROOT_PATH"] = str(ISOLATED)
os.environ["DATABASE_URL"] = "sqlite:///" + str(ISOLATED / "identity.db").replace("\\", "/")
# A stale configuration file must never misidentify the installed application.
os.environ["VERSION"] = "1.0.0"
os.environ["APP_VERSION"] = "1.0.0"

import httpx
from app.main import app
from app.version import BUILD_ID as CURRENT_BUILD_ID, VERSION as CURRENT_VERSION


async def main():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        info = (await client.get("/health/info")).json()
        schema = (await client.get("/openapi.json")).json()
        login = await client.get("/login")
    actual = {
        "health_version": info.get("version"),
        "health_build_id": info.get("build_id"),
        "openapi_version": schema["info"]["version"],
        "login_status": login.status_code,
        "login_asset_version_106": "?v=1.0.6" in login.text,
        "one_click_flow": info.get("one_click_flow"),
    }
    print(json.dumps(actual, ensure_ascii=False, indent=2))
    assert actual["health_version"] == CURRENT_VERSION, "Health does not identify the installed release"
    assert actual["openapi_version"] == CURRENT_VERSION, "API still reports stale configuration version"
    assert actual["health_build_id"] == CURRENT_BUILD_ID, "Integrated build identity is not distinguishable"
    assert actual["login_status"] == 200 and actual["login_asset_version_106"]
    assert actual["one_click_flow"] is True
    print("REAL_ASGI_RELEASE_IDENTITY_PASS")


if __name__ == "__main__":
    asyncio.run(main())
