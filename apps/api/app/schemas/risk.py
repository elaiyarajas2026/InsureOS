"""Strictly-typed per-line-of-business risk detail contracts (stored in submissions.risk_details / policies.insured_risks)."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.enums import LineOfBusiness


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- personal auto
class Driver(_Strict):
    name: str
    age: int = Field(ge=15, le=100)
    years_licensed: int = Field(ge=0)
    relationship: Literal["NAMED_INSURED", "SPOUSE", "CHILD", "OTHER"] = "NAMED_INSURED"
    at_fault_accidents_3y: int = Field(0, ge=0)
    violations_3y: int = Field(0, ge=0)
    dui_5y: bool = False
    license_suspended: bool = False


class Vehicle(_Strict):
    vin: str = Field(min_length=17, max_length=17)
    year: int = Field(ge=1950, le=2030)
    make: str
    model: str
    body_type: Literal["SEDAN", "SUV", "TRUCK", "COUPE", "MINIVAN", "EV", "SPORTS"] = "SEDAN"
    value: float = Field(gt=0)
    usage: Literal["PLEASURE", "COMMUTE", "BUSINESS", "RIDESHARE"] = "COMMUTE"
    annual_mileage: int = Field(ge=0)
    salvage_title: bool = False
    anti_theft: bool = False
    lienholder: str | None = None


class PersonalAutoRisk(_Strict):
    lob: Literal["PERSONAL_AUTO"] = "PERSONAL_AUTO"
    garaging_zip: str
    drivers: list[Driver] = Field(min_length=1)
    vehicles: list[Vehicle] = Field(min_length=1)
    prior_insurance_lapse_days: int = Field(0, ge=0)
    prior_carrier: str | None = None
    telematics_opt_in: bool = False


# ---------------------------------------------------------------- property
class HomeownersRisk(_Strict):
    lob: Literal["HOMEOWNERS"] = "HOMEOWNERS"
    property_address: str
    year_built: int = Field(ge=1800, le=2030)
    construction: Literal["FRAME", "MASONRY", "MASONRY_VENEER", "FIRE_RESISTIVE"]
    square_feet: int = Field(gt=300)
    stories: int = Field(1, ge=1, le=5)
    roof_type: Literal["ASPHALT_SHINGLE", "METAL", "TILE", "SLATE", "WOOD_SHAKE", "FLAT"]
    roof_age_years: int = Field(ge=0)
    protection_class: int = Field(ge=1, le=10)
    coverage_a_dwelling: float = Field(gt=0)
    distance_to_coast_miles: float = Field(ge=0)
    flood_zone: Literal["X", "B", "C", "A", "AE", "V", "VE"] = "X"
    wildfire_score: int = Field(ge=0, le=100)
    occupancy: Literal["OWNER", "SEASONAL", "TENANT_OCCUPIED"] = "OWNER"
    vacancy_days: int = Field(0, ge=0)
    wood_stove: bool = False
    swimming_pool: bool = False
    trampoline: bool = False
    dog_breed: str | None = None
    updated_electrical: bool = True
    updated_plumbing: bool = True
    monitored_alarm: bool = False
    mortgagee: str | None = None


class RentersRisk(_Strict):
    lob: Literal["RENTERS"] = "RENTERS"
    property_address: str
    coverage_c_personal_property: float = Field(gt=0)
    construction: Literal["FRAME", "MASONRY", "MASONRY_VENEER", "FIRE_RESISTIVE"] = "FRAME"
    protection_class: int = Field(5, ge=1, le=10)
    dog_breed: str | None = None


class UmbrellaRisk(_Strict):
    lob: Literal["UMBRELLA"] = "UMBRELLA"
    requested_limit: int = Field(ge=1_000_000)
    underlying_auto_bi_per_occurrence: int = Field(ge=0)
    underlying_home_liability: int = Field(ge=0)
    vehicles_count: int = Field(ge=0)
    youthful_drivers: int = Field(0, ge=0)
    properties_count: int = Field(1, ge=0)
    watercraft: bool = False
    swimming_pool: bool = False


class TermLifeRisk(_Strict):
    lob: Literal["TERM_LIFE"] = "TERM_LIFE"
    insured_age: int = Field(ge=18, le=80)
    face_amount: float = Field(ge=50_000)
    term_years: Literal[10, 15, 20, 30]
    tobacco_user: bool = False
    health_class: Literal["PREFERRED_PLUS", "PREFERRED", "STANDARD_PLUS", "STANDARD", "TABLE_RATED"]
    hazardous_avocation: bool = False
    beneficiaries: list[str] = Field(default_factory=list)


class ScheduledItem(_Strict):
    category: Literal["JEWELRY", "FINE_ART", "WATCHES", "COLLECTIBLES", "CAMERAS", "MUSICAL_INSTRUMENTS"]
    description: str
    appraised_value: float = Field(gt=0)
    appraisal_age_years: int = Field(0, ge=0)


class ValuableArticlesRisk(_Strict):
    lob: Literal["VALUABLE_ARTICLES"] = "VALUABLE_ARTICLES"
    items: list[ScheduledItem] = Field(min_length=1)
    stored_in_safe: bool = False
    monitored_alarm: bool = False


class CyberRisk(_Strict):
    lob: Literal["CYBER"] = "CYBER"
    insured_type: Literal["HOUSEHOLD", "SMALL_BUSINESS"]
    annual_revenue: float = Field(ge=0)
    employees: int = Field(ge=0)
    records_held: int = Field(ge=0)
    mfa_enabled: bool = False
    offline_backups: bool = False
    prior_incidents_3y: int = Field(0, ge=0)
    industry: str | None = None


# ---------------------------------------------------------------- commercial
class CommercialVehicle(_Strict):
    vin: str = Field(min_length=17, max_length=17)
    year: int
    make: str
    model: str
    weight_class: Literal["LIGHT", "MEDIUM", "HEAVY", "EXTRA_HEAVY"]
    value: float = Field(gt=0)


class CommercialAutoRisk(_Strict):
    lob: Literal["COMMERCIAL_AUTO"] = "COMMERCIAL_AUTO"
    business_class: str
    vehicles: list[CommercialVehicle] = Field(min_length=1)
    drivers_count: int = Field(ge=1)
    drivers_with_major_violations: int = Field(0, ge=0)
    radius_miles: int = Field(ge=0)
    hazmat: bool = False
    years_in_business: int = Field(ge=0)
    garaging_zip: str


class CommercialPropertyRisk(_Strict):
    lob: Literal["COMMERCIAL_PROPERTY", "BUSINESS_OWNERS"] = "COMMERCIAL_PROPERTY"
    business_name: str
    business_class: str  # appetite class key, see UW-CL §2
    naics_code: str
    annual_revenue: float = Field(ge=0)
    employees: int = Field(ge=0)
    years_in_business: int = Field(ge=0)
    property_address: str
    building_value: float = Field(ge=0)
    business_personal_property: float = Field(ge=0)
    business_income_limit: float = Field(0, ge=0)
    construction: Literal["FRAME", "JOISTED_MASONRY", "NON_COMBUSTIBLE", "MASONRY_NON_COMBUSTIBLE", "FIRE_RESISTIVE"]
    year_built: int
    sprinklered: bool = False
    protection_class: int = Field(ge=1, le=10)
    cooking_with_hood_suppression: bool | None = None
    wildfire_score: int = Field(0, ge=0, le=100)
    flood_zone: Literal["X", "B", "C", "A", "AE", "V", "VE"] = "X"

    @property
    def total_insured_value(self) -> float:
        return self.building_value + self.business_personal_property + self.business_income_limit


RISK_MODELS: dict[LineOfBusiness, type[_Strict]] = {
    LineOfBusiness.PERSONAL_AUTO: PersonalAutoRisk,
    LineOfBusiness.HOMEOWNERS: HomeownersRisk,
    LineOfBusiness.RENTERS: RentersRisk,
    LineOfBusiness.UMBRELLA: UmbrellaRisk,
    LineOfBusiness.TERM_LIFE: TermLifeRisk,
    LineOfBusiness.VALUABLE_ARTICLES: ValuableArticlesRisk,
    LineOfBusiness.CYBER: CyberRisk,
    LineOfBusiness.COMMERCIAL_AUTO: CommercialAutoRisk,
    LineOfBusiness.COMMERCIAL_PROPERTY: CommercialPropertyRisk,
    LineOfBusiness.BUSINESS_OWNERS: CommercialPropertyRisk,
}


def validate_risk_details(lob: LineOfBusiness | str, data: dict) -> BaseModel:
    """Validate a raw risk_details dict against the contract for its line of business."""
    lob = LineOfBusiness(lob)
    model = RISK_MODELS[lob]
    if lob is LineOfBusiness.BUSINESS_OWNERS:
        data = {**data, "lob": "BUSINESS_OWNERS"}
    return model.model_validate(data)
