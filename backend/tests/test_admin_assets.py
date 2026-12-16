"""Admin can add asset numbers used by the record forms."""

from fastapi.testclient import TestClient

from tests.conftest import auth_header


def test_admin_can_add_asset_for_forms(client: TestClient) -> None:
    admin = auth_header(client, "admin")
    categories = client.get("/api/v1/lists/vehicle_type", headers=admin).json()["items"]
    types = client.get("/api/v1/lists/model", headers=admin).json()["items"]
    assert categories and types
    payload = {
        "asset_number": "007-99-001",
        "asset_category": categories[0]["label"],
        "asset_type": types[0]["label"],
    }
    created = client.post("/api/v1/assets", headers=admin, json=payload)
    assert created.status_code == 201, created.text
    assert created.json()["asset_number"] == "007-99-001"

    listed = client.get("/api/v1/assets", headers=admin)
    assert listed.status_code == 200
    numbers = {item["asset_number"]: item for item in listed.json()["items"]}
    assert numbers["007-99-001"]["asset_category"] == payload["asset_category"]
    assert numbers["007-99-001"]["asset_type"] == payload["asset_type"]

    duplicate = client.post("/api/v1/assets", headers=admin, json=payload)
    assert duplicate.status_code == 400

    unknown = client.post(
        "/api/v1/assets",
        headers=admin,
        json={
            "asset_number": "007-99-002",
            "asset_category": "Not a category",
            "asset_type": types[0]["label"],
        },
    )
    assert unknown.status_code == 400


def test_operator_cannot_add_asset(client: TestClient) -> None:
    operator = auth_header(client, "operator")
    admin = auth_header(client, "admin")
    categories = client.get("/api/v1/lists/vehicle_type", headers=admin).json()["items"]
    types = client.get("/api/v1/lists/model", headers=admin).json()["items"]
    denied = client.post(
        "/api/v1/assets",
        headers=operator,
        json={
            "asset_number": "007-99-003",
            "asset_category": categories[0]["label"],
            "asset_type": types[0]["label"],
        },
    )
    assert denied.status_code == 403
