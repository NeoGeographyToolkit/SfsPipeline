import numpy as np


def ground_azimuth_numpy(glat, glon, slat, slon):
    """
    Computes the ground azimuth between the ground point and another point of interest.

    implemented based on logic in https://github.com/DOI-USGS/ISIS3/blob/3aa6d786147dfcddc3775f1537c84304d886a92f/isis/src/base/objs/Camera/Camera.cpp#L2267

    Longitudes may be in any convention (0 to 360, -180 to 180, or a mix), as only
    their difference, wrapped to [-180, 180), is used.

    Parameters:
        glat (ndarray): Latitude of the ground point (array-like).
        glon (ndarray): Longitude of the ground point (array-like).
        slat (ndarray): Latitude of the subspacecraft or subsolar point (array-like).
        slon (ndarray): Longitude of the subspacecraft or subsolar point (array-like).

    Returns:
        ndarray: Azimuth in degrees, clockwise from north, in [0, 360).
    """
    glat = np.asarray(glat, dtype=float)
    glon = np.asarray(glon, dtype=float)
    slat = np.asarray(slat, dtype=float)
    slon = np.asarray(slon, dtype=float)

    # Colatitudes, measured from the pole of the ground point's hemisphere
    southern_hemisphere = glat < 0.0
    a = np.deg2rad(np.where(southern_hemisphere, 90.0 + slat, 90.0 - slat))
    b = np.deg2rad(np.where(southern_hemisphere, 90.0 + glat, 90.0 - glat))

    # Longitude of the target relative to the ground point, in [-180, 180).
    # Positive means the target is to the east.
    dlon = np.mod(slon - glon + 180.0, 360.0) - 180.0
    east = dlon >= 0.0

    # Compute the central angle
    cos_a = np.cos(a)
    cos_b = np.cos(b)
    sin_a = np.sin(a)
    sin_b = np.sin(b)
    C = np.deg2rad(np.abs(dlon))
    c = np.arccos(np.clip(cos_a * cos_b + sin_a * sin_b * np.cos(C), -1.0, 1.0))

    # Compute the angle at the ground point between the pole and the target
    with np.errstate(divide='ignore', invalid='ignore'):
        intermediate = (cos_a - cos_b * np.cos(c)) / (sin_b * np.sin(c))
    intermediate = np.nan_to_num(intermediate, nan=0.0, posinf=0.0, neginf=0.0)
    A = np.rad2deg(np.arccos(np.clip(intermediate, -1.0, 1.0)))

    # Convert to an azimuth clockwise from north
    azimuth = np.where(southern_hemisphere,
                       np.where(east, 180.0 - A, 180.0 + A),
                       np.where(east, A, 360.0 - A))

    return np.mod(azimuth, 360.0)


def ground_azimuth_scalar(glat: float, glon: float, slat: float, slon: float)-> float:
    """
    Computes the ground azimuth between a ground point and another point of interest
    given scalar latitude/longitude values. Same as ground_azimuth_numpy. The type
    hints are kept, as DuckDB uses them when this is registered as a SQL function.

    Parameters:
        glat (float): Latitude of the ground point.
        glon (float): Longitude of the ground point.
        slat (float): Latitude of the subspacecraft or subsolar point.
        slon (float): Longitude of the subspacecraft or subsolar point.

    Returns:
        float: Azimuth in degrees, clockwise from north, in [0, 360).
    """
    return float(ground_azimuth_numpy(glat, glon, slat, slon))
