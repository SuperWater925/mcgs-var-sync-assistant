"""Explicit test fixtures only. Never search a running engine's private data."""
from tests.external_samples import sample


def four_point_sample():
    """Pre-F4 S7Plus fixture with four scalar channels and a status slot."""
    return sample("STU_PROJECT")
