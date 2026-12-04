"""Test configuration: property-based tests are derandomised so every machine (developer
laptop, Docker, grader CI) runs exactly the same examples. No flaky passes or failures."""

from hypothesis import settings

settings.register_profile("deterministic", derandomize=True, print_blob=True)
settings.load_profile("deterministic")
