# services/api-gateway/src/pdrd_api_gateway/domain/equipment_bundle.py

"""Доступность комплекта фиксированной редакции поиска оборудования."""


def bundle_status(search: dict) -> str:
    """Отличает завершённый поиск с пропусками от ошибки обработки или фоновой порции."""
    status = search.get("status")
    if status == "completed":
        return "complete"
    products, results = search.get("identities"), search.get("results")
    if (
        status == "incomplete"
        and search.get("warning") == ""
        and isinstance(products, list)
        and products
        and isinstance(results, list)
        and len(results) == len(products)
        and all(
            isinstance(row, dict)
            and row.get("status")
            in {
                "found",
                "local",
                "not_found",
                "incomplete",
                "needs_review",
                "not_checked",
            }
            for row in results
        )
    ):
        return "partial"
    return "unavailable"
