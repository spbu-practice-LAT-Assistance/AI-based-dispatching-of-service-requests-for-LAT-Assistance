import asyncio
import json
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from database import async_session
from models.contractor import Contractor


async def seed_contractors() -> None:
    sample_path = Path(__file__).resolve().parent.parent / "mock_data" / "sample_contractors.json"
    raw_items = json.loads(sample_path.read_text(encoding="utf-8"))

    async with async_session() as session:
        inserted = 0
        updated = 0

        for item in raw_items:
            contractor_id = UUID(item["id"])
            existing = await session.scalar(
                select(Contractor).where(Contractor.id == contractor_id)
            )

            payload = {
                "company_name": item["company_name"],
                "contact_phone": item.get("contact_phone"),
                "service_types": item.get("service_types", []),
                "service_area": item.get("service_area", []),
                "rating": item.get("rating"),
                "avg_response_minutes": item.get("avg_response_minutes"),
                "active_requests_count": item.get("active_requests_count", 0),
                "max_concurrent_requests": item.get("max_concurrent_requests", 1),
                "location_lat": item.get("location_lat"),
                "location_lon": item.get("location_lon"),
                "vehicle_types": item.get("vehicle_types", []),
                "is_available": item.get("is_available", True),
            }

            if existing is None:
                session.add(Contractor(id=contractor_id, **payload))
                inserted += 1
            else:
                for key, value in payload.items():
                    setattr(existing, key, value)
                updated += 1

        await session.commit()
        print(f"Готово: добавлено {inserted}, обновлено {updated} исполнителей.")


if __name__ == "__main__":
    asyncio.run(seed_contractors())