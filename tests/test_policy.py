"""Compatibility test entry point for the policy matrix suite.

The repository's policy coverage lives in ``test_policy_matrix.py``. This
module preserves the verification command's historical ``test_policy.py``
path without duplicating the tests themselves.
"""

from test_policy_matrix import *  # noqa: F403
