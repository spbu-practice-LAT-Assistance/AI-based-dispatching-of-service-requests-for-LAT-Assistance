"""Shared machine vocabulary for request readiness and its public projection."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict


class ReadinessCode(StrEnum):
    MISSING_FIELD = "missing_field"
    FIELD_CLEARED = "field_cleared"
    UNTRUSTED_SOURCE = "untrusted_source"
    STALE_NLP_FACT = "stale_nlp_fact"
    INVALID_VALUE = "invalid_value"
    UNKNOWN_SERVICE = "unknown_service"
    UNSUPPORTED_DISPATCH_PROFILE = "unsupported_dispatch_profile"
    INSUFFICIENT_ADDRESS = "insufficient_address"
    INCOMPLETE_COORDINATES = "incomplete_coordinates"
    INVALID_COORDINATE = "invalid_coordinate"
    UNVERIFIED_COORDINATES = "unverified_coordinates"
    EQUIPMENT_REQUIRED = "equipment_required"
    UNKNOWN_EQUIPMENT = "unknown_equipment"
    EQUIPMENT_CONFIRMATION_REQUIRED = "equipment_confirmation_required"
    EQUIPMENT_COVERAGE_UNCONFIRMED = "equipment_coverage_unconfirmed"
    BLOCKING_CONFLICT = "blocking_conflict"
    REJECTED_NLP_FACT = "rejected_nlp_fact"


ReadinessPath = Literal[
    "service_type", "issue_type", "issue_description", "city",
    "location_address", "location_lat", "location_lon", "destination_address", "destination_lat", "destination_lon",
    "vehicle_category", "vehicle_brand", "vehicle_model", "vehicle_year", "vehicle_license_plate", "vehicle_vin",
    "execution_conditions", "execution_conditions.wheels_locked", "execution_conditions.access_restricted",
    "execution_conditions.details", "equipment_requirements",
]


class BlockingReason(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    code: ReadinessCode
    paths: list[ReadinessPath]
