"""
Search endpoints for artisan and service discovery
"""

import math
from decimal import Decimal
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from geoalchemy2.elements import WKTElement
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.db.models.artisan_profile import ArtisanProfile, AvailabilityStatus
from app.db.models.portfolio import Portfolio
from app.db.models.service import Service, UserService
from app.db.models.service_category import ServiceCategory
from app.db.models.user import User
from app.schemas.search import (
    ArtisanSearchResponse,
    ArtisanSearchResult,
    NearbyArtisanSummary,
    ServiceAvailability,
)
from app.utils.location import create_point

router = APIRouter()


def _listable_artisans(search_point_geog, radius_meters: float) -> tuple:
    """Conditions an artisan must meet to be shown to a customer at this point."""
    return (
        User.is_active == True,
        ArtisanProfile.location.isnot(None),
        ArtisanProfile.availability_status == AvailabilityStatus.AVAILABLE,
        func.ST_DWithin(ArtisanProfile.location, search_point_geog, radius_meters),
        # The artisan's own travel limit; NULL means they have not set one.
        or_(
            ArtisanProfile.service_radius_km.is_(None),
            func.ST_DWithin(
                ArtisanProfile.location,
                search_point_geog,
                ArtisanProfile.service_radius_km * 1000,
            ),
        ),
    )


def _offers_service(condition):
    return ArtisanProfile.user_id.in_(
        select(UserService.user_id)
        .join(Service, UserService.service_id == Service.id)
        .where(condition)
    )


@router.get("/artisans", response_model=ArtisanSearchResponse)
def search_artisans(
    latitude: float = Query(..., ge=-90, le=90, description="Search latitude"),
    longitude: float = Query(..., ge=-180, le=180, description="Search longitude"),
    radius_km: float = Query(10.0, ge=0.1, le=100, description="Search radius in kilometers"),
    category_id: Optional[int] = Query(None, description="Filter by service category"),
    service_ids: Optional[str] = Query(None, description="Comma-separated service IDs"),
    min_hourly_rate: Optional[Decimal] = Query(None, ge=0, description="Minimum hourly rate"),
    max_hourly_rate: Optional[Decimal] = Query(None, ge=0, description="Maximum hourly rate"),
    min_rating: Optional[float] = Query(None, ge=0, le=5, description="Minimum average rating"),
    verified_only: bool = Query(False, description="Show only verified artisans"),
    min_years_experience: Optional[int] = Query(
        None, ge=0, description="Minimum years of experience"
    ),
    sort_by: str = Query(
        "distance",
        description="Sort by: distance, rating, price, experience, jobs_completed, response_time",
    ),
    sort_order: str = Query("asc", description="Sort order: asc or desc"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    db: Session = Depends(get_db),
):
    """
    Search for artisans based on location and various filters.

    Only available artisans whose own coverage radius reaches the search point are returned.
    Uses PostGIS for efficient proximity searches and returns results
    with calculated distances from the search location.
    """
    # Create search point
    search_point = create_point(latitude, longitude)
    search_point_geog = WKTElement(search_point, srid=4326)

    distance = func.ST_Distance(ArtisanProfile.location, search_point_geog)

    query = (
        db.query(ArtisanProfile, User, (distance / 1000).label("distance_km"))
        .join(User, ArtisanProfile.user_id == User.id)
        .filter(*_listable_artisans(search_point_geog, radius_km * 1000))
    )

    # Apply filters
    filters_applied = {"radius_km": radius_km, "verified_only": verified_only}

    if category_id:
        query = query.filter(_offers_service(Service.category_id == category_id))
        filters_applied["category_id"] = category_id

    if service_ids:
        try:
            service_id_list = [int(sid) for sid in service_ids.split(",")]
        except ValueError:
            raise HTTPException(
                status_code=422, detail="service_ids must be a comma-separated list of numbers"
            )
        query = query.filter(_offers_service(Service.id.in_(service_id_list)))
        filters_applied["service_ids"] = service_id_list

    if min_hourly_rate is not None:
        query = query.filter(
            or_(
                ArtisanProfile.hourly_rate_min >= min_hourly_rate,
                ArtisanProfile.hourly_rate_max >= min_hourly_rate,
            )
        )
        filters_applied["min_hourly_rate"] = float(min_hourly_rate)

    if max_hourly_rate is not None:
        query = query.filter(
            or_(
                ArtisanProfile.hourly_rate_min <= max_hourly_rate,
                ArtisanProfile.hourly_rate_max <= max_hourly_rate,
            )
        )
        filters_applied["max_hourly_rate"] = float(max_hourly_rate)

    if min_rating is not None:
        query = query.filter(ArtisanProfile.average_rating >= min_rating)
        filters_applied["min_rating"] = min_rating

    if verified_only:
        query = query.filter(ArtisanProfile.is_verified == True)

    if min_years_experience is not None:
        query = query.filter(ArtisanProfile.years_of_experience >= min_years_experience)
        filters_applied["min_years_experience"] = min_years_experience

    # Apply sorting. Artisans missing the sorted value go last in either direction, and ties
    # break on distance then id so pages never overlap.
    sort_column = {
        "rating": ArtisanProfile.average_rating,
        "price": func.coalesce(ArtisanProfile.hourly_rate_min, ArtisanProfile.hourly_rate_max),
        "experience": ArtisanProfile.years_of_experience,
        "jobs_completed": ArtisanProfile.total_jobs_completed,
        "response_time": ArtisanProfile.response_time_avg_minutes,
    }.get(sort_by, distance)
    ordering = sort_column.desc() if sort_order == "desc" else sort_column.asc()
    query = query.order_by(ordering.nulls_last(), distance, ArtisanProfile.id)

    # Get total count
    total = query.count()

    # Apply pagination
    offset = (page - 1) * page_size
    results = query.offset(offset).limit(page_size).all()

    # Build response
    artisan_results = []
    for artisan_profile, user, distance_km in results:
        # Get services offered by this artisan
        services = (
            db.query(Service.name)
            .join(UserService, UserService.service_id == Service.id)
            .filter(UserService.user_id == user.id)
            .all()
        )
        service_names = [s.name for s in services]

        categories = (
            db.query(ServiceCategory.name)
            .join(Service, Service.category_id == ServiceCategory.id)
            .join(UserService, UserService.service_id == Service.id)
            .filter(UserService.user_id == user.id)
            .order_by(ServiceCategory.display_order, ServiceCategory.name)
            .all()
        )
        category_name = categories[0].name if categories else None

        # Get a portfolio sample
        portfolio_sample = (
            db.query(Portfolio.image_url)
            .filter(Portfolio.artisan_id == user.id)
            .order_by(Portfolio.display_order)
            .first()
        )

        artisan_results.append(
            ArtisanSearchResult(
                id=str(user.id),
                full_name=user.full_name,
                profile_picture=user.profile_picture_url,
                location_address=artisan_profile.location_address,
                service_radius_km=artisan_profile.service_radius_km,
                hourly_rate_min=artisan_profile.hourly_rate_min,
                hourly_rate_max=artisan_profile.hourly_rate_max,
                years_of_experience=artisan_profile.years_of_experience,
                specialization=artisan_profile.specialization,
                is_verified=artisan_profile.is_verified,
                availability_status=artisan_profile.availability_status.value,
                average_rating=artisan_profile.average_rating,
                total_ratings=artisan_profile.total_ratings,
                total_jobs_completed=artisan_profile.total_jobs_completed,
                response_time_avg_minutes=artisan_profile.response_time_avg_minutes,
                acceptance_rate=artisan_profile.acceptance_rate,
                distance_km=round(distance_km, 2),
                services=service_names,
                category_name=category_name,
                portfolio_sample=portfolio_sample.image_url if portfolio_sample else None,
            )
        )

    total_pages = math.ceil(total / page_size)

    return ArtisanSearchResponse(
        results=artisan_results,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        search_location={"latitude": latitude, "longitude": longitude},
        filters_applied=filters_applied,
    )


@router.get("/services/availability", response_model=List[ServiceAvailability])
def get_service_availability(
    latitude: float = Query(..., ge=-90, le=90, description="Search latitude"),
    longitude: float = Query(..., ge=-180, le=180, description="Search longitude"),
    radius_km: float = Query(10.0, ge=0.1, le=100, description="Search radius in kilometers"),
    category_id: Optional[int] = Query(None, description="Filter by category"),
    db: Session = Depends(get_db),
):
    """
    Get service availability in a specific location.

    Returns aggregated statistics about available services and artisans
    in the specified area.
    """
    # Create search point
    search_point = create_point(latitude, longitude)
    search_point_geog = WKTElement(search_point, srid=4326)
    radius_meters = radius_km * 1000

    # Query for service availability
    query = (
        db.query(
            Service.id.label("service_id"),
            Service.name.label("service_name"),
            ServiceCategory.id.label("category_id"),
            ServiceCategory.name.label("category_name"),
            func.count(func.distinct(ArtisanProfile.id)).label("artisans_available"),
            func.avg(ArtisanProfile.hourly_rate_min).label("average_hourly_rate"),
            func.avg(ArtisanProfile.average_rating).label("average_rating"),
            func.min(func.ST_Distance(ArtisanProfile.location, search_point_geog) / 1000).label(
                "closest_distance_km"
            ),
        )
        .join(UserService, UserService.service_id == Service.id)
        .join(User, UserService.user_id == User.id)
        .join(ArtisanProfile, ArtisanProfile.user_id == User.id)
        .join(ServiceCategory, Service.category_id == ServiceCategory.id)
        .filter(*_listable_artisans(search_point_geog, radius_meters))
    )

    if category_id:
        query = query.filter(ServiceCategory.id == category_id)

    query = query.group_by(
        Service.id, Service.name, ServiceCategory.id, ServiceCategory.name
    ).order_by(ServiceCategory.name, Service.name)

    results = query.all()

    availability_list = []
    for result in results:
        availability_list.append(
            ServiceAvailability(
                service_id=result.service_id,
                service_name=result.service_name,
                category_id=result.category_id,
                category_name=result.category_name,
                artisans_available=result.artisans_available,
                average_hourly_rate=(
                    round(result.average_hourly_rate, 2) if result.average_hourly_rate else None
                ),
                average_rating=round(result.average_rating, 1) if result.average_rating else None,
                closest_artisan_distance_km=(
                    round(result.closest_distance_km, 2) if result.closest_distance_km else None
                ),
            )
        )

    return availability_list


@router.get("/artisans/nearby/summary", response_model=NearbyArtisanSummary)
def get_nearby_artisans_summary(
    latitude: float = Query(..., ge=-90, le=90, description="Search latitude"),
    longitude: float = Query(..., ge=-180, le=180, description="Search longitude"),
    radius_km: float = Query(10.0, ge=0.1, le=100, description="Search radius in kilometers"),
    db: Session = Depends(get_db),
):
    """
    Get summary statistics of nearby artisans.

    Provides an overview of artisans available in the specified area.
    """
    # Create search point
    search_point = create_point(latitude, longitude)
    search_point_geog = WKTElement(search_point, srid=4326)
    radius_meters = radius_km * 1000

    # Get summary statistics
    summary = (
        db.query(
            func.count(func.distinct(ArtisanProfile.id)).label("total_artisans"),
            func.count(
                func.distinct(case((ArtisanProfile.is_verified == True, ArtisanProfile.id)))
            ).label("total_verified"),
            func.count(
                func.distinct(
                    case(
                        (
                            ArtisanProfile.availability_status == AvailabilityStatus.AVAILABLE,
                            ArtisanProfile.id,
                        )
                    )
                )
            ).label("total_available"),
            func.avg(ArtisanProfile.average_rating).label("average_rating"),
            func.min(func.ST_Distance(ArtisanProfile.location, search_point_geog) / 1000).label(
                "min_distance"
            ),
            func.max(func.ST_Distance(ArtisanProfile.location, search_point_geog) / 1000).label(
                "max_distance"
            ),
        )
        .join(User, ArtisanProfile.user_id == User.id)
        .filter(*_listable_artisans(search_point_geog, radius_meters))
        .first()
    )

    # Get count of unique services offered
    services_count = (
        db.query(func.count(func.distinct(Service.id)))
        .join(UserService, UserService.service_id == Service.id)
        .join(User, UserService.user_id == User.id)
        .join(ArtisanProfile, ArtisanProfile.user_id == User.id)
        .filter(*_listable_artisans(search_point_geog, radius_meters))
        .scalar()
    )

    return NearbyArtisanSummary(
        total_artisans=summary.total_artisans or 0,
        total_verified=summary.total_verified or 0,
        total_available=summary.total_available or 0,
        services_offered=services_count or 0,
        average_rating=round(summary.average_rating, 1) if summary.average_rating else 0.0,
        distance_range_km={
            "min": round(summary.min_distance, 2) if summary.min_distance else 0.0,
            "max": round(summary.max_distance, 2) if summary.max_distance else 0.0,
        },
    )
