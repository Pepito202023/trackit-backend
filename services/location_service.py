"""
TrackIt System - Location Service
Handles reverse geocoding and location tracking
"""

from geopy.geocoders import Nominatim
from geopy.exc import GeocoderTimedOut, GeocoderServiceError
import time
import logging

logger = logging.getLogger(__name__)

# USTP Oroquieta City Campus (Brgy. Mobod)
CAMPUS_LAT = 8.49831
CAMPUS_LNG = 123.78678
CAMPUS_RADIUS_METERS = 500.0


class LocationService:
    """Service for reverse geocoding and location operations"""
    
    _geocoder = None

    @staticmethod
    def parse_coordinate(value):
        if value is None:
            return None
        if hasattr(value, 'latitude') and hasattr(value, 'longitude'):
            try:
                return float(value.latitude)
            except (TypeError, ValueError):
                return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                return float(text)
            except ValueError:
                return None
        if isinstance(value, dict):
            return LocationService.parse_coordinate(
                value.get('latitude')
                or value.get('_latitude')
                or value.get('lat')
                or value.get('y')
            )
        return None

    @classmethod
    def extract_hte_coordinates(cls, company):
        if not company:
            return None, None
        lat = cls.parse_coordinate(
            company.get('latitude', company.get('lat', company.get('geoLat')))
        )
        lng = cls.parse_coordinate(
            company.get('longitude', company.get('lng', company.get('lon', company.get('geoLng'))))
        )
        if lat is not None and lng is not None:
            return lat, lng
        nested = (
            company.get('geo')
            or company.get('geopoint')
            or company.get('geoPoint')
            or company.get('coordinates')
            or company.get('gps')
            or company.get('location')
        )
        if nested is not None and hasattr(nested, 'latitude') and hasattr(nested, 'longitude'):
            try:
                return float(nested.latitude), float(nested.longitude)
            except (TypeError, ValueError):
                pass
        if isinstance(nested, dict):
            nlat = cls.parse_coordinate(
                nested.get('latitude') or nested.get('_latitude') or nested.get('lat')
            )
            nlng = cls.parse_coordinate(
                nested.get('longitude') or nested.get('_longitude') or nested.get('lng') or nested.get('lon')
            )
            if nlat is not None and nlng is not None:
                return nlat, nlng
        if isinstance(nested, str) and ',' in nested:
            parts = nested.split(',', 1)
            try:
                return float(parts[0].strip()), float(parts[1].strip())
            except ValueError:
                pass
        return None, None

    @staticmethod
    def looks_like_ustp_oroquieta_campus(name=None, address=None):
        """Return True only when the name/address explicitly identifies USTP
        (requires 'ustp' OR 'university of science' in the text, in addition
        to a Philippine place reference).  Plain 'oroquieta' + 'campus' is no
        longer sufficient to trigger the USTP coordinate substitution."""
        text = f'{name or ""} {address or ""}'.lower()
        if not text.strip():
            return False
        # Require a clear USTP identifier
        mentions_ustp = (
            'ustp' in text
            or 'university of science' in text
        )
        if not mentions_ustp:
            return False
        # Also require a local place reference
        mentions_place = (
            'oroquieta' in text
            or 'mobod' in text
            or 'canubay' in text
            or 'misamis occidental' in text
        )
        return mentions_place

    @classmethod
    def is_near_ustp_oroquieta_campus(cls, lat, lng):
        return cls.is_within_radius(
            float(lat), float(lng), CAMPUS_LAT, CAMPUS_LNG,
            radius_meters=CAMPUS_RADIUS_METERS,
        )

    @classmethod
    def geocode_address(cls, address, timeout=8):
        query = (address or '').strip()
        if not query:
            return None, None
        try:
            geocoder = cls._get_geocoder()
            location = geocoder.geocode(query, timeout=timeout)
            if location:
                return float(location.latitude), float(location.longitude)
        except Exception as e:
            logger.warning(f'Forward geocode failed for {query!r}: {e}')
        return None, None
    
    @classmethod
    def _get_geocoder(cls):
        """Get or create Nominatim geocoder"""
        if cls._geocoder is None:
            cls._geocoder = Nominatim(user_agent="trackit_attendance_system")
        return cls._geocoder
    
    @classmethod
    def get_address_from_coordinates(cls, latitude, longitude, timeout=10):
        """
        Get address from GPS coordinates using reverse geocoding
        
        Args:
            latitude: GPS latitude
            longitude: GPS longitude
            timeout: Request timeout in seconds
            
        Returns:
            str: Formatted address or None if not found
        """
        if latitude is None or longitude is None:
            return None
            
        try:
            geocoder = cls._get_geocoder()
            location = geocoder.reverse(
                f"{latitude}, {longitude}",
                timeout=timeout,
                language='en'
            )
            
            if location and location.address:
                return cls._format_address(location.address)
                
        except GeocoderTimedOut:
            logger.warning(f"Geocoding timeout for {latitude}, {longitude}")
        except GeocoderServiceError as e:
            logger.error(f"Geocoding service error: {e}")
        except Exception as e:
            logger.error(f"Geocoding error: {e}")
            
        return None
    
    @classmethod
    def _format_address(cls, raw_address):
        """
        Format raw address into readable format
        
        Args:
            raw_address: Raw address from geocoder
            
        Returns:
            str: Formatted address
        """
        if not raw_address:
            return ""
            
        parts = raw_address.split(', ')
        if len(parts) >= 2:
            street = parts[0] if parts[0] else ''
            city = parts[1] if len(parts) > 1 else ''
            region = parts[2] if len(parts) > 2 else ''
            
            if street and city:
                return f"{street}, {city}"
            elif city:
                return city
                
        return raw_address
    
    @classmethod
    def get_location_details(cls, latitude, longitude):
        """
        Get detailed location info from coordinates
        
        Args:
            latitude: GPS latitude
            longitude: GPS longitude
            
        Returns:
            dict: Location details including address, city, region, country
        """
        if latitude is None or longitude is None:
            return None
            
        try:
            geocoder = cls._get_geocoder()
            location = geocoder.reverse(
                f"{latitude}, {longitude}",
                timeout=10,
                language='en'
            )
            
            if location:
                addr = location.raw.get('address', {})
                return {
                    'street': addr.get('road', '') or addr.get('street', ''),
                    'city': addr.get('city', '') or addr.get('municipality', ''),
                    'region': addr.get('state', ''),
                    'country': addr.get('country', ''),
                    'postal_code': addr.get('postcode', ''),
                    'full_address': location.address,
                    'latitude': latitude,
                    'longitude': longitude
                }
                
        except Exception as e:
            logger.error(f"Error getting location details: {e}")
            
        return {
            'latitude': latitude,
            'longitude': longitude,
            'full_address': f"{latitude}, {longitude}"
        }
    
    @classmethod
    def is_within_radius(cls, user_lat, user_lon, target_lat, target_lon, radius_meters=100):
        """
        Check if user location is within radius of target location
        
        Args:
            user_lat: User latitude
            user_lon: User longitude
            target_lat: Target latitude
            target_lon: Target longitude
            radius_meters: Radius in meters
            
        Returns:
            bool: True if within radius
        """
        from math import radians, cos, sin, asin, sqrt
        
        def haversine(lat1, lon1, lat2, lon2):
            R = 6371000
            phi1, phi2 = radians(lat1), radians(lat2)
            dphi = radians(lat2 - lat1)
            dlambda = radians(lon2 - lon1)
            
            a = sin(dphi/2)**2 + cos(phi1)*cos(phi2)*sin(dlambda/2)**2
            c = 2 * asin(sqrt(a))
            return R * c
        
        distance = haversine(user_lat, user_lon, target_lat, target_lon)
        return distance <= radius_meters
