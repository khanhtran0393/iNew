from collections import Counter


def test_openapi_operation_ids_are_unique():
    from app.main import app

    operation_ids = [
        operation["operationId"]
        for path_operations in app.openapi()["paths"].values()
        for operation in path_operations.values()
        if "operationId" in operation
    ]
    duplicates = sorted(
        operation_id
        for operation_id, count in Counter(operation_ids).items()
        if count > 1
    )

    assert duplicates == [], f"Duplicate OpenAPI operation IDs: {duplicates}"
