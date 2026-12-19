"""sandbox_profiles: a profile may carry only the fields the jail understands."""

from __future__ import annotations

import pytest

from claude_on_the_fly import sandbox, sandbox_profiles, settings


@pytest.mark.parametrize(
    "rules",
    [{"extra_path": ["/x"]}, {"hosts": [], "write_path": []}, "not-a-mapping"],
    ids=["typo-in-field", "one-bad-field-among-good", "not-a-mapping"],
)
def test_a_profile_with_an_unknown_field_is_refused_by_name(monkeypatch, rules):
    """A misspelt `extra_paths` would otherwise load as a profile that grants
    nothing, and the operator would believe the narrowing was in force."""
    monkeypatch.setattr(
        settings, "startup_value", lambda path, default=None: {"p": rules}
    )
    with pytest.raises(
        sandbox.SandboxModeError, match=r"invalid fields in sandbox\.profiles\.p"
    ):
        sandbox_profiles.profiles()
