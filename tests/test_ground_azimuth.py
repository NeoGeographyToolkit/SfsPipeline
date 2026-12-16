#!/usr/bin/env python
"""
Tests for sfs.ground_azimuth. The reference azimuth is found with vectors: the
direction to the target is projected onto the local east and north unit vectors at
the ground point. Run with pytest, or directly as a script.
"""

import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from sfs.ground_azimuth import ground_azimuth_numpy, ground_azimuth_scalar  # noqa: E402

# Tolerance in degrees. The arccos in the ISIS formula loses about 1e-6 degrees near 0 and 180.
TOL = 1e-5


def unit_vec(lat, lon):
    lat = np.deg2rad(lat)
    lon = np.deg2rad(lon)
    return np.stack([np.cos(lat) * np.cos(lon),
                     np.cos(lat) * np.sin(lon),
                     np.sin(lat)], axis=-1)


def reference_azimuth(glat, glon, slat, slon):
    g = unit_vec(glat, glon)
    t = unit_vec(slat, slon)
    lat = np.deg2rad(np.asarray(glat, dtype=float))
    lon = np.deg2rad(np.asarray(glon, dtype=float))
    east = np.stack([-np.sin(lon), np.cos(lon), np.zeros_like(lon)], axis=-1)
    north = np.stack([-np.sin(lat) * np.cos(lon),
                      -np.sin(lat) * np.sin(lon),
                      np.cos(lat)], axis=-1)
    d = t - g
    az = np.rad2deg(np.arctan2(np.sum(d * east, axis=-1), np.sum(d * north, axis=-1)))
    return np.mod(az, 360.0)


def angle_error(a, b):
    d = np.mod(np.abs(np.asarray(a) - np.asarray(b)), 360.0)
    return np.minimum(d, 360.0 - d)


def random_points(rng, n, lat_range, lon_range):
    return rng.uniform(*lat_range, n), rng.uniform(*lon_range, n)


def check_random(lon_g, lon_s, lat_g=(-89.0, 89.0), lat_s=(-89.0, 89.0), n=100000, seed=0):
    rng = np.random.default_rng(seed)
    glat, glon = random_points(rng, n, lat_g, lon_g)
    slat, slon = random_points(rng, n, lat_s, lon_s)
    ref = reference_azimuth(glat, glon, slat, slon)
    az = ground_azimuth_numpy(glat, glon, slat, slon)
    err = angle_error(az, ref)
    assert err.max() < TOL, f'max error {err.max()} deg'
    assert np.all((az >= 0.0) & (az < 360.0))
    # The scalar version on a subset
    m = 2000
    az_s = np.array([ground_azimuth_scalar(*v) for v in
                     zip(glat[:m], glon[:m], slat[:m], slon[:m])])
    assert np.all(az_s == az[:m])


def test_lon_0_360():
    check_random((0.0, 360.0), (0.0, 360.0), seed=1)


def test_lon_minus180_180():
    check_random((-180.0, 180.0), (-180.0, 180.0), seed=2)


def test_mixed_conventions():
    # Ground in -180 to 180, target in 0 to 360, and the reverse
    check_random((-180.0, 180.0), (0.0, 360.0), seed=3)
    check_random((0.0, 360.0), (-180.0, 180.0), seed=4)


def test_south_polar():
    # Ground near the south pole, Sun near the equator, as at the M2M sites
    check_random((0.0, 360.0), (0.0, 360.0), lat_g=(-89.9, -80.0), lat_s=(-1.6, 1.6), seed=5)


def test_mixed_convention_shifts_agree():
    # The same points with longitudes shifted by multiples of 360 give the same azimuth
    rng = np.random.default_rng(6)
    glat, glon = random_points(rng, 10000, (-89.0, 89.0), (0.0, 360.0))
    slat, slon = random_points(rng, 10000, (-89.0, 89.0), (0.0, 360.0))
    az = ground_azimuth_numpy(glat, glon, slat, slon)
    for kg, ks in [(-1, 0), (0, -1), (1, -2), (-2, 1)]:
        az2 = ground_azimuth_numpy(glat, glon + 360.0 * kg, slat, slon + 360.0 * ks)
        assert angle_error(az, az2).max() < TOL


def test_cardinal_directions():
    # Ground point, target, expected azimuth
    cases = [
        ((10.0, 30.0), (40.0, 30.0), 0.0),      # due north
        ((10.0, 30.0), (-20.0, 30.0), 180.0),   # due south
        ((-80.0, 200.0), (-60.0, 200.0), 0.0),  # due north, southern hemisphere
        ((-80.0, 200.0), (-89.0, 200.0), 180.0),
        ((0.0, 10.0), (0.0, 40.0), 90.0),       # due east on the equator
        ((0.0, 10.0), (0.0, -20.0), 270.0),     # due west on the equator
        ((0.0, 350.0), (0.0, 10.0), 90.0),      # east across the 0/360 seam
        ((0.0, -170.0), (0.0, 170.0), 270.0),   # west across the 180 seam
        ((0.0, 170.0), (0.0, -170.0), 90.0),    # east, mixed conventions
    ]
    for (glat, glon), (slat, slon), expected in cases:
        az = ground_azimuth_scalar(glat, glon, slat, slon)
        assert isinstance(az, float)
        assert angle_error(az, expected) < TOL, (glat, glon, slat, slon, az, expected)
        az_n = ground_azimuth_numpy(np.array([glat]), np.array([glon]),
                                    np.array([slat]), np.array([slon]))[0]
        assert az_n == az


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    for t in tests:
        t()
        print(f'{t.__name__}: pass')
