"""Mock-сервис подбора подрядчика, имитирующий CatBoost-ранжирование.

В продакшене здесь будет:
1. Фильтрация подрядчиков по зоне, типу услуги, доступности
2. Ранжирование CatBoost/scikit-learn моделью
3. Расчёт ETA через OSRM/Яндекс
"""

from __future__ import annotations

import random
import uuid

from schemas.request import ContractorAssignment

MOCK_CONTRACTORS = [
    "ЭвакуСервис Москва",
    "АвтоПомощь 24",
    "Дорожный Ангел",
    "СпасАвто",
    "ЛАТ Партнёр Север",
    "ТехПомощь Плюс",
    "Эвакуатор Экспресс",
    "АвтоСпас Юг",
]


def select_contractor() -> ContractorAssignment:
    """Имитация подбора лучшего подрядчика.

    В реальной системе:
    - Получаем список кандидатов из БД
    - Считаем расстояние через OSRM
    - Ранжируем через CatBoost по фичам:
      расстояние, загрузка, рейтинг, % отказов, SLA-история
    - Возвращаем лучшего

    Сейчас — возвращаем случайного.
    """
    return ContractorAssignment(
        contractor_id=uuid.uuid4(),
        contractor_name=random.choice(MOCK_CONTRACTORS),
        estimated_arrival_minutes=random.randint(15, 90),
        distance_km=round(random.uniform(2.0, 50.0), 1),
        rating=round(random.uniform(4.0, 5.0), 2),
    )
