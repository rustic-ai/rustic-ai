"""Tests for MarketplaceSkillToolset, with a local source in place of a remote one."""

from pathlib import Path
import shutil

import pytest

from rustic_ai.core.guild.dsl import AgentSpec
from rustic_ai.llm_agent.react import ReActAgent, ReActAgentConfig
from rustic_ai.skills.marketplace import MarketplaceError, SkillMarketplace
from rustic_ai.skills.models import SkillSource
from rustic_ai.skills.toolset import MarketplaceSkillToolset


def write_skill(source, text: str) -> None:
    skill = source / "greeter"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(f"---\nname: greeter\ndescription: Greets\n---\n\n{text}\n")


@pytest.fixture
def settings(temp_dir, monkeypatch) -> dict:
    """Two sources with a skill of the same name."""
    for name in ("ours", "theirs"):
        write_skill(temp_dir / name, f"From {name}")
        source = SkillSource(name=name, type="local", location=str(temp_dir / name), skills_path="")
        monkeypatch.setitem(SkillMarketplace.KNOWN_SOURCES, name, source)
    monkeypatch.delitem(SkillMarketplace.KNOWN_SOURCES, "anthropic")
    return {
        "skill_names": ["greeter"],
        "install_path": str(temp_dir / "installed"),
        "cache_path": str(temp_dir / "cache"),
    }


def test_an_installed_skill_is_used_as_it_is(settings, temp_dir):
    MarketplaceSkillToolset(source="ours", **settings)
    write_skill(temp_dir / "ours", "Changed")

    assert "From ours" in MarketplaceSkillToolset(source="ours", **settings).get_system_prompt_addition()


def test_force_installs_again(settings, temp_dir):
    MarketplaceSkillToolset(source="ours", **settings)
    write_skill(temp_dir / "ours", "Changed")

    toolset = MarketplaceSkillToolset(source="ours", force=True, **settings)

    assert "Changed" in toolset.get_system_prompt_addition()
    assert toolset.model_dump()["force"] is True


def test_an_agents_spec_can_be_loaded_again(settings):
    toolset = MarketplaceSkillToolset(source="theirs", **settings)
    spec = AgentSpec(
        name="Greeter",
        description="Greets",
        class_name=ReActAgent.get_qualified_class_name(),
        properties=ReActAgentConfig(model="gpt-4o", toolset=toolset),
    )

    loaded = AgentSpec.model_validate_json(spec.model_dump_json())

    assert "From theirs" in loaded.props.toolset.get_system_prompt_addition()


@pytest.mark.parametrize("source", ["ours", "theirs"])
def test_a_skill_comes_from_the_named_source(settings, source):
    toolset = MarketplaceSkillToolset(source=source, **settings)

    assert f"From {source}" in toolset.get_system_prompt_addition()


def test_an_unknown_source_is_refused(settings):
    with pytest.raises(ValueError, match="Unknown skill source 'typo'. Known sources: ours, theirs"):
        MarketplaceSkillToolset(source="typo", **settings)


def test_a_failed_install_leaves_nothing_behind(settings, temp_dir, monkeypatch):
    def fail(source, target, **kwargs):
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text("half")
        raise OSError("disk full")

    monkeypatch.setattr("rustic_ai.skills.marketplace.shutil.copytree", fail)

    with pytest.raises(ValueError, match="disk full"):
        MarketplaceSkillToolset(source="ours", **settings)

    assert list((temp_dir / "installed" / "ours").iterdir()) == []


def test_sources_with_a_skill_of_the_same_name_are_kept_apart(settings):
    MarketplaceSkillToolset(source="ours", **settings)

    assert "From theirs" in MarketplaceSkillToolset(source="theirs", **settings).get_system_prompt_addition()


def test_a_skill_that_another_process_installs_meanwhile_is_used(settings, monkeypatch):
    discover = SkillMarketplace.discover

    def discover_slowly(marketplace, *args):
        monkeypatch.setattr(SkillMarketplace, "discover", discover)
        MarketplaceSkillToolset(source="ours", **settings)
        return discover(marketplace, *args)

    monkeypatch.setattr(SkillMarketplace, "discover", discover_slowly)

    assert "From ours" in MarketplaceSkillToolset(source="ours", **settings).get_system_prompt_addition()


@pytest.mark.parametrize("step", ["copytree", "rename"])
def test_a_failed_reinstall_keeps_the_old_skill(settings, monkeypatch, step):
    MarketplaceSkillToolset(source="ours", **settings)
    rename = Path.rename

    def fail(source, target, **kwargs):
        if step == "rename" and source.name != "new":
            return rename(source, target)
        raise OSError("disk full")

    monkeypatch.setattr(*((shutil, "copytree", fail) if step == "copytree" else (Path, "rename", fail)))
    with pytest.raises(ValueError, match="disk full"):
        MarketplaceSkillToolset(source="ours", force=True, **settings)
    monkeypatch.setattr(*((shutil, "copytree", None) if step == "copytree" else (Path, "rename", rename)))

    assert "From ours" in MarketplaceSkillToolset(source="ours", **settings).get_system_prompt_addition()


def test_a_read_only_skill_can_be_installed(settings, temp_dir):
    skill = temp_dir / "ours" / "greeter"
    skill.chmod(0o555)
    try:
        for force in (False, True):
            toolset = MarketplaceSkillToolset(source="ours", force=force, **settings)
            assert "From ours" in toolset.get_system_prompt_addition()
    finally:
        skill.chmod(0o755)


@pytest.mark.parametrize("name", ["../greeter", "a/b", "/tmp/greeter", "..", ""])
def test_a_skill_name_cannot_lead_out_of_the_install_path(temp_dir, name):
    marketplace = SkillMarketplace(install_path=temp_dir / "installed")

    for use in (marketplace.install, marketplace.uninstall, marketplace.get_installed_skill_path):
        with pytest.raises(MarketplaceError, match="Not a skill name"):
            use(name)


def test_an_empty_tool_prefix_is_kept(settings):
    toolset = MarketplaceSkillToolset(source="ours", tool_prefix="", **settings)

    assert toolset.model_dump()["tool_prefix"] == ""
