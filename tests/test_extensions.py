"""Per-subsystem extension hooks: loading, ordering, and each failure policy."""

import logging
import sys
import types

import pytest

from claude_on_the_fly import extensions
from claude_on_the_fly.extensions import ExtensionContext, ExtensionError, Hooks

CONTEXT = ExtensionContext(platform="slack", frontend=None)


def _configure(monkeypatch, **values):
    names = {
        "intake": extensions.INTAKE.env,
        "recovery": extensions.RECOVERY.env,
        "jobs": extensions.JOBS.env,
        "slack_suggestion": extensions.SLACK_SUGGESTION.env,
    }
    by_env = {names[key]: value for key, value in values.items()}
    monkeypatch.setattr(
        extensions.settings, "get", lambda name, default="": by_env.get(name, default)
    )


@pytest.fixture
def plugin_module(monkeypatch):
    """A throwaway module the loader can import by dotted path."""
    module = types.ModuleType("cotf_test_plugin")
    monkeypatch.setitem(sys.modules, "cotf_test_plugin", module)
    return module


class TestLoading:
    def test_no_configuration_loads_no_hooks(self, monkeypatch):
        _configure(monkeypatch)
        hooks = extensions.load(extensions.INTAKE, CONTEXT)
        assert hooks.empty

    def test_a_factory_is_called_with_the_context(self, monkeypatch, plugin_module):
        seen = []

        class Hook:
            def __init__(self, context):
                seen.append(context)

        plugin_module.Hook = Hook
        _configure(monkeypatch, intake="cotf_test_plugin:Hook")
        hooks = extensions.load(extensions.INTAKE, CONTEXT)
        assert not hooks.empty
        assert seen == [CONTEXT]

    def test_an_instance_is_used_as_it_is(self, monkeypatch, plugin_module):
        instance = types.SimpleNamespace(claim=lambda *_: True)
        plugin_module.HOOK = instance
        _configure(monkeypatch, intake="cotf_test_plugin:HOOK")
        assert extensions.load(extensions.INTAKE, CONTEXT).items == (instance,)

    def test_paths_keep_their_configured_order(self, monkeypatch, plugin_module):
        plugin_module.FIRST = types.SimpleNamespace(name="first")
        plugin_module.SECOND = types.SimpleNamespace(name="second")
        _configure(
            monkeypatch, intake="cotf_test_plugin:SECOND, cotf_test_plugin:FIRST"
        )
        names = [h.name for h in extensions.load(extensions.INTAKE, CONTEXT).items]
        assert names == ["second", "first"]

    @pytest.mark.parametrize(
        "path",
        ["no_such_module_for_cotf:Hook", "cotf_test_plugin:Missing", "no-colon"],
    )
    def test_a_bad_import_path_refuses_to_load(self, monkeypatch, plugin_module, path):
        _configure(monkeypatch, jobs=path)
        with pytest.raises(ExtensionError, match=r"extensions\.jobs"):
            extensions.load(extensions.JOBS, CONTEXT)

    def test_a_hook_built_for_another_version_refuses_to_load(
        self, monkeypatch, plugin_module
    ):
        plugin_module.HOOK = types.SimpleNamespace(api_version=99)
        _configure(monkeypatch, recovery="cotf_test_plugin:HOOK")
        with pytest.raises(ExtensionError, match="version 99"):
            extensions.load(extensions.RECOVERY, CONTEXT)

    def test_each_subsystem_has_its_own_version(self):
        kinds = (
            extensions.INTAKE,
            extensions.RECOVERY,
            extensions.JOBS,
            extensions.SLACK_SUGGESTION,
        )
        assert {kind.key for kind in kinds} == {
            "intake",
            "recovery",
            "jobs",
            "slack_suggestion",
        }
        assert all(kind.oldest == 1 and kind.version == 2 for kind in kinds)


class Intake:
    def __init__(self, claim=False, dispatch=None, cancel=(), failure=False):
        self._claim, self._dispatch = claim, dispatch
        self._cancel, self._failure = cancel, failure
        self.calls = []

    def claim(self, chat_id, text, route):
        self.calls.append(("claim", chat_id, text))
        if isinstance(self._claim, Exception):
            raise self._claim
        return self._claim

    async def dispatch(self, chat_id, turn, route):
        self.calls.append(("dispatch", chat_id))
        if isinstance(self._dispatch, Exception):
            raise self._dispatch
        return self._dispatch

    def cancel(self, chat_id):
        return list(self._cancel)

    async def on_failure(self, entry, exc, park):
        if isinstance(self._failure, Exception):
            raise self._failure
        return self._failure


class TestIntakePolicy:
    def test_the_first_claim_wins(self):
        first, second = Intake(claim=True), Intake(claim=True)
        assert Hooks((first, second)).claim(1, "hi", {}) is True
        assert second.calls == []

    def test_a_hook_without_a_method_is_skipped(self):
        bare = types.SimpleNamespace()
        assert Hooks((bare,)).claim(1, "hi", {}) is False

    def test_a_claim_that_raises_fails_closed(self):
        hooks = Hooks((Intake(claim=RuntimeError("review store down")),))
        with pytest.raises(RuntimeError):
            hooks.claim(1, "hi", {})

    async def test_the_first_dispatch_result_wins(self):
        first, second = Intake(dispatch=None), Intake(dispatch="pending")
        assert await Hooks((first, second)).dispatch(1, object(), {}) == "pending"

    async def test_a_dispatch_that_raises_fails_closed(self):
        hooks = Hooks((Intake(dispatch=RuntimeError("source denied")),))
        with pytest.raises(RuntimeError):
            await hooks.dispatch(1, object(), {})

    def test_cancel_collects_every_hooks_turns(self):
        hooks = Hooks((Intake(cancel=["a"]), Intake(cancel=["b", "c"])))
        assert hooks.cancel(1) == ["a", "b", "c"]

    async def test_on_failure_reports_the_first_owner(self):
        hooks = Hooks((Intake(failure=False), Intake(failure=True)))
        assert await hooks.on_failure(object(), RuntimeError(), lambda: True) is True

    async def test_on_failure_that_raises_keeps_the_entry(self, caplog):
        # Closed: the entry stays owned, so no generic reply goes out for a turn
        # the hook may already have started writing.
        hooks = Hooks((Intake(failure=RuntimeError("ledger gone")),))
        with caplog.at_level(logging.ERROR):
            assert await hooks.on_failure(object(), RuntimeError(), lambda: 1) is True
        assert "on_failure" in caplog.text


class Recovery:
    def __init__(self, owned=(), raises=None):
        self._owned, self._raises = set(owned), raises
        self.resumed = []

    def owned(self):
        if self._raises:
            raise self._raises
        return self._owned

    async def resume(self, journal, replay):
        if self._raises:
            raise self._raises
        self.resumed.append(journal)

    async def tick(self, journal, replay, busy):
        if self._raises:
            raise self._raises
        self.resumed.append(("tick", frozenset(busy)))


class TestRecoveryPolicy:
    def test_owned_is_the_union(self):
        hooks = Hooks((Recovery(owned={"a"}), Recovery(owned={"b"})))
        assert hooks.owned() == {"a", "b"}

    async def test_a_failing_hook_is_logged_and_skipped(self, caplog):
        good = Recovery(owned={"b"})
        hooks = Hooks((Recovery(raises=RuntimeError("boom")), good))
        with caplog.at_level(logging.ERROR):
            assert hooks.owned() == {"b"}
            await hooks.resume("journal", None)
            await hooks.tick("journal", None, {7})
        assert good.resumed == ["journal", ("tick", frozenset({7}))]
        assert caplog.text.count("boom") == 3


class TestJobsPolicy:
    def test_wrap_chains_in_order(self):
        class Wrap:
            def __init__(self, tag):
                self.tag = tag

            def wrap(self, runner, notifier):
                return [*runner, self.tag], notifier

        assert Hooks((Wrap("a"), Wrap("b"))).wrap([], "n") == (["a", "b"], "n")

    def test_a_failing_wrap_keeps_what_it_was_given(self, caplog):
        class Broken:
            def wrap(self, runner, notifier):
                raise RuntimeError("bad wrapper")

        with caplog.at_level(logging.ERROR):
            assert Hooks((Broken(),)).wrap("r", "n") == ("r", "n")
        assert "bad wrapper" in caplog.text


class TestSuggestionPolicy:
    async def test_every_hook_must_admit_the_press(self):
        class Admit:
            def __init__(self, answer):
                self.answer = answer

            async def before_record(self, press):
                return self.answer

        assert await Hooks((Admit(True), Admit(True))).before_record("p") is True
        assert await Hooks((Admit(True), Admit(False))).before_record("p") is False

    async def test_a_hook_that_raises_refuses_the_press(self, caplog):
        class Broken:
            async def before_record(self, press):
                raise PermissionError("menu readback unavailable")

        with caplog.at_level(logging.WARNING):
            assert await Hooks((Broken(),)).before_record("p") is False
        assert "menu readback unavailable" in caplog.text


class TestConfigFile:
    def test_a_yaml_list_loads_in_order(self, operator_settings, plugin_module):
        plugin_module.A = types.SimpleNamespace(name="a")
        plugin_module.B = types.SimpleNamespace(name="b")
        operator_settings.write_text(
            "extensions:\n  intake:\n    - cotf_test_plugin:B\n    - cotf_test_plugin:A\n"
        )
        hooks = extensions.load(extensions.INTAKE, CONTEXT)
        assert [hook.name for hook in hooks.items] == ["b", "a"]

    def test_a_misspelled_subsystem_refuses_to_start(self, operator_settings):
        # Hooks load code, so `extensions:` is a security section: a typo that
        # silently dropped a review hook would send unreviewed replies.
        from claude_on_the_fly import settings

        operator_settings.write_text("extensions:\n  intaek:\n    - x:y\n")
        with pytest.raises(settings.SettingsError, match="intaek"):
            settings.check_operator_settings()
