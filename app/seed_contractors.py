import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select

from database import async_session
from models.contractor import Contractor, ContractorRating, ContractorServicePrice


def _default_truck_profiles(item: dict[str, Any]) -> tuple[dict[str, float], dict[str, float]]:
    """Подбирает валидные габаритно-весовые профили эвакуатора под специализацию исполнителя."""
    service_types = set(item.get("service_types") or [])
    vehicles_text = " ".join(item.get("vehicle_types") or []).lower()

    if "lcv_box_towing" in service_types:
        return (
            {"height_m": 3.1, "width_m": 2.45, "length_m": 8.2, "weight_t": 5.8, "max_weight_t": 11.9},
            {"height_m": 3.7, "width_m": 2.5, "length_m": 8.5, "weight_t": 9.3, "max_weight_t": 11.9},
        )
    if "компактный эвакуатор" in vehicles_text:
        return (
            {"height_m": 2.05, "width_m": 2.1, "length_m": 5.8, "weight_t": 2.9, "max_weight_t": 5.0},
            {"height_m": 2.45, "width_m": 2.15, "length_m": 6.0, "weight_t": 4.5, "max_weight_t": 5.0},
        )
    if service_types == {"vehicle_relocation"}:
        return (
            {"height_m": 2.5, "width_m": 2.1, "length_m": 6.0, "weight_t": 2.8, "max_weight_t": 5.0},
            {"height_m": 2.8, "width_m": 2.1, "length_m": 6.0, "weight_t": 3.5, "max_weight_t": 5.0},
        )
    return (
        {"height_m": 2.7, "width_m": 2.25, "length_m": 6.8, "weight_t": 3.8, "max_weight_t": 7.5},
        {"height_m": 3.3, "width_m": 2.3, "length_m": 7.0, "weight_t": 6.2, "max_weight_t": 7.5},
    )


async def seed_contractors() -> None:
    sample_path = Path(__file__).resolve().parent.parent / "mock_data" / "sample_contractors.json"
    raw_items = json.loads(sample_path.read_text(encoding="utf-8"))

    async with async_session() as session:
        inserted = 0
        updated = 0
        prices_upserted = 0

        for item in raw_items:
            contractor_id = str(item["id"])
            existing = await session.scalar(
                select(Contractor).where(Contractor.id == contractor_id)
            )
            default_empty, default_loaded = _default_truck_profiles(item)

            payload = {
                "name": item["company_name"],
                "is_active": True,
                "latitude": item.get("location_lat"),
                "longitude": item.get("location_lon"),
                "empty_profile": item.get("empty_profile") or default_empty,
                "loaded_profile": item.get("loaded_profile") or default_loaded,
                "contact_phone": item.get("contact_phone"),
                "service_types": item.get("service_types", []),
                "service_area": item.get("service_area", []),
                "vehicle_types": item.get("vehicle_types", []),
                "avg_response_minutes": item.get("avg_response_minutes"),
                "max_concurrent_requests": item.get("max_concurrent_requests", 1),
            }

            if existing is None:
                # После перезапуска смена и занятость определяются текущими заказами.
                session.add(Contractor(
                    id=contractor_id, **payload,
                    active_requests_count=item.get("active_requests_count", 0),
                    is_available=item.get("is_available", True),
                ))
                inserted += 1
            else:
                for key, value in payload.items():
                    setattr(existing, key, value)
                updated += 1

            raw_rating = item.get("rating")
            if raw_rating is not None:
                score = round(float(raw_rating) * 20.0, 2)
                existing_rating = await session.get(ContractorRating, contractor_id)
                if existing_rating is None:
                    session.add(
                        ContractorRating(
                            contractor_id=contractor_id,
                            score=score,
                            is_neutral=False,
                            note="Seed data",
                        )
                    )

            raw_prices: dict[str, dict[str, Any]] = item.get("service_prices") or {}
            existing_prices = {
                row.service_type: row
                for row in (
                    await session.scalars(
                        select(ContractorServicePrice).where(
                            ContractorServicePrice.contractor_id == contractor_id
                        )
                    )
                ).all()
            }

            for service_type, price_data in raw_prices.items():
                base_price = Decimal(str(price_data["base_price"]))
                price_per_minute = Decimal(str(price_data["price_per_minute"]))
                price_row = existing_prices.get(service_type)
                if price_row is None:
                    session.add(
                        ContractorServicePrice(
                            contractor_id=contractor_id,
                            service_type=service_type,
                            base_price=base_price,
                            price_per_minute=price_per_minute,
                        )
                    )
                else:
                    price_row.base_price = base_price
                    price_row.price_per_minute = price_per_minute
                prices_upserted += 1

            for stale_service_type, stale_row in existing_prices.items():
                if stale_service_type not in raw_prices:
                    await session.delete(stale_row)

        await session.commit()
        print(
            f"Готово: добавлено {inserted}, обновлено {updated} исполнителей, "
            f"синхронизировано {prices_upserted} тарифов."
        )


if __name__ == "__main__":
    asyncio.run(seed_contractors())
