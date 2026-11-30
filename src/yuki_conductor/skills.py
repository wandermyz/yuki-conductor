"""Skill discovery for spawned Claude Code sessions.

yuki-conductor spawns headless ``claude -p`` runs to do work. A headless run
gets **no available-skills listing** — not for plugin skills, not for user-scope
skills, not even for project-scope skills in ``<cwd>/.claude/skills``. Skills
still *resolve* by name via the ``Skill`` tool in every one of those scopes; they
are simply never advertised. So the model can use any skill it is told about,
and will never discover one on its own.

This module closes that gap by rebuilding the listing an interactive session
would have shown, and appending it to the system prompt. Skills are grouped into
tiers, and a skill declares its tier by *where it lives*:

``YUKI``
    yuki-conductor's own capabilities — the bundled ``plugins/yuki-conductor``
    plugin plus any dirs contributed by **enabled** registry plugins (see
    ``plugins.enabled_skill_dirs``). Injected with ``--plugin-dir`` and
    advertised in **every** session, whatever the cwd.

``PROJECT``
    ``<cwd>/.claude/skills``. Advertised only when the session runs in that
    project. This is where a skill belongs when it only makes sense inside one
    repo (e.g. restarting the daemon, which is meaningful only in the
    yuki-conductor checkout).

``ALWAYS``
    User-scope skills named in ``workspace/skills.yaml`` under ``always:``.
    Promoted out of the ambient tier and advertised in every session. The list
    lives in the workspace, outside the repo, so private capabilities can be
    promoted without naming them in git.

``USER``
    Everything else in ``~/.claude/skills`` — listed so the session knows the
    same skills an interactive one would, without special emphasis.

The last three tiers are only reachable because ``ClaudeCodeHarness`` passes
``--setting-sources user,project,local``; a headless run loads no settings, and
therefore no skills, by default.

Finally, an optional personal prompt at ``workspace/system-prompt.md`` is
appended verbatim. It lives outside the repo, so it can carry usage guidance for
private capabilities (internal CLIs, MCP servers) that must not be committed
here. After it come the instructions configured for the run's project in the
Projects view, if any (``ProjectStore.for_cwd``).
"""

import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from yuki_conductor import config
from yuki_conductor.config import (
    SKILLS_CONFIG_FILE,
    SYSTEM_PROMPT_FILE,
    USER_SKILLS_DIR,
    project_dir,
)
from yuki_conductor.store import ProjectStore

logger = logging.getLogger(__name__)

class Tier(Enum):
    """Scope of a skill, which decides how prominently it is advertised."""

    YUKI = "yuki"
    PROJECT = "project"
    ALWAYS = "always"
    USER = "user"


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    tier: Tier
    source: Path


# --------------------------------------------------------------------------
# Plugin directories (the YUKI tier)
# --------------------------------------------------------------------------


def _bundled_plugin_dir() -> Path:
    return project_dir() / "plugins" / "yuki-conductor"


def _is_plugin_dir(path: Path) -> bool:
    return (path / ".claude-plugin" / "plugin.json").is_file()


def skill_plugin_dirs() -> list[str]:
    """Return plugin directories to inject into spawned Claude Code sessions.

    The bundled yuki-conductor plugin comes first, followed by the dirs
    contributed by every **enabled, healthy** registry plugin — whether it
    declares them in a ``yuki-plugin.yaml`` manifest or through the
    ``yuki_conductor.skill_plugins`` entry-point group. A disabled plugin
    contributes nothing, so toggling it off also stops advertising its skills.
    Invalid or missing directories are skipped with a warning.
    """
    from yuki_conductor.plugins import enabled_skill_dirs

    dirs: list[str] = []

    bundled = _bundled_plugin_dir()
    if _is_plugin_dir(bundled):
        dirs.append(str(bundled))
    else:
        logger.warning("Bundled skill plugin missing at %s", bundled)

    for path in enabled_skill_dirs():
        if _is_plugin_dir(path):
            dirs.append(str(path))
        else:
            logger.warning("Skill plugin dir %s is not a valid plugin dir", path)

    return dirs


# --------------------------------------------------------------------------
# Frontmatter parsing
# --------------------------------------------------------------------------


def _parse_frontmatter_field(text: str, field: str) -> str | None:
    """Extract a top-level YAML scalar or folded (``>``) field from frontmatter.

    Deliberately minimal — SKILL.md frontmatter only ever uses plain scalars and
    folded blocks, so a YAML dependency isn't warranted.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            break
        if not line.startswith(f"{field}:"):
            continue
        value = line[len(field) + 1 :].strip()
        if value not in (">", "|", ">-", "|-"):
            return value.strip("'\"") or None
        folded = []
        for cont in lines[i + 1 :]:
            if cont.strip() == "---" or (cont.strip() and not cont.startswith((" ", "\t"))):
                break
            folded.append(cont.strip())
        return " ".join(p for p in folded if p) or None
    return None


def _read_skill(skill_md: Path, tier: Tier) -> Skill | None:
    """Build a Skill from a SKILL.md, or None if it can't be read."""
    try:
        text = skill_md.read_text(encoding="utf-8")
    except OSError:
        logger.warning("Could not read skill file %s", skill_md, exc_info=True)
        return None
    return Skill(
        name=_parse_frontmatter_field(text, "name") or skill_md.parent.name,
        description=_parse_frontmatter_field(text, "description") or "",
        tier=tier,
        source=skill_md.parent,
    )


def _scan_skill_dir(root: Path, tier: Tier) -> list[Skill]:
    """Read every ``<root>/*/SKILL.md`` into a Skill of the given tier."""
    if not root.is_dir():
        return []
    found = []
    for skill_md in sorted(root.glob("*/SKILL.md")):
        skill = _read_skill(skill_md, tier)
        if skill is not None:
            found.append(skill)
    return found


# --------------------------------------------------------------------------
# Workspace config (the ALWAYS tier)
# --------------------------------------------------------------------------


def _always_skill_names() -> list[str]:
    """Names of user-scope skills to advertise in every session.

    Read from ``workspace/skills.yaml``::

        always:
          - some-internal-cli

    That file is outside the repo, so a private skill can be promoted without
    being named in git.
    """
    if not SKILLS_CONFIG_FILE.is_file():
        return []
    try:
        import yaml

        data = yaml.safe_load(SKILLS_CONFIG_FILE.read_text(encoding="utf-8")) or {}
    except Exception:
        logger.warning("Could not parse %s", SKILLS_CONFIG_FILE, exc_info=True)
        return []
    names = data.get("always") or []
    if not isinstance(names, list):
        logger.warning("%s: 'always' must be a list, got %r", SKILLS_CONFIG_FILE, type(names))
        return []
    return [str(n).strip() for n in names if str(n).strip()]


# --------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------


def resolve_skills(cwd: Path | str | None = None, plugin_dirs: list[str] | None = None) -> list[Skill]:
    """Return every skill reachable in a session, tagged with its tier.

    ``cwd`` is the session's working directory; it decides which project-scope
    skills apply. Names are deduplicated across tiers in priority order
    (yuki > project > always > user), so a project skill shadowing a user skill
    of the same name is listed once, under the more specific tier.
    """
    if plugin_dirs is None:
        plugin_dirs = skill_plugin_dirs()

    collected: list[Skill] = []
    for plugin_dir in plugin_dirs:
        collected.extend(_scan_skill_dir(Path(plugin_dir) / "skills", Tier.YUKI))

    if cwd is not None:
        collected.extend(_scan_skill_dir(Path(cwd) / ".claude" / "skills", Tier.PROJECT))

    always = set(_always_skill_names())
    user_skills = _scan_skill_dir(USER_SKILLS_DIR, Tier.USER)
    for skill in user_skills:
        tier = Tier.ALWAYS if skill.name in always else Tier.USER
        collected.append(Skill(skill.name, skill.description, tier, skill.source))

    missing = always - {s.name for s in user_skills}
    for name in sorted(missing):
        logger.warning(
            "%s lists %r under 'always', but no such skill in %s",
            SKILLS_CONFIG_FILE,
            name,
            USER_SKILLS_DIR,
        )

    seen: set[str] = set()
    resolved: list[Skill] = []
    for skill in collected:
        if skill.name in seen:
            continue
        seen.add(skill.name)
        resolved.append(skill)
    return resolved


# --------------------------------------------------------------------------
# Prompt rendering
# --------------------------------------------------------------------------


_INTRO = (
    "You are running as an agent spawned by yuki-conductor, a personal daemon "
    "that bridges the user's chat apps to coding agents and runs scheduled tasks. "
    "You are not being run interactively by the user."
)

# Claude Code only: a headless run gets no skill listing, so we synthesize one.
_SKILLS_INTRO = (
    "The skills below are available to you, but this session receives no "
    "automatic skill listing, so they will not appear anywhere else in your "
    "context. Invoke one by name with the `Skill` tool. When a request matches a "
    "skill's description, prefer that skill over improvising with generic tools "
    "— especially over OS-level schedulers or unrelated CLIs."
)

_ATTACHMENTS = (
    "To send the user a file (an image, a report) with your final response, put "
    "`<attachment>/absolute/path/to/file</attachment>` anywhere in it. The tag is "
    "removed from the text and the file is delivered as a native attachment on "
    "whatever chat surface the user is on. Files the user sends you arrive the "
    "same way, as `<attachment>` tags at the start of their message."
)

def _data_dirs() -> str:
    """Where yuki-conductor keeps its files, and what may go in each.

    Read at render time so `YUKI_CONDUCTOR_DATA_DIR` / `_WORKSPACE_DIR`
    overrides (and the test fixtures that rebind them) show the real paths.
    """
    data_dir = config.DATA_DIR
    workspace = config.WORKSPACE_DIR
    secrets = data_dir / ".secrets"
    return (
        "## yuki-conductor data directories\n"
        "\n"
        f"- `{workspace}` is the user's workspace. It is meant to be synced "
        "through git or a cloud drive (often via a symlink), so put only things "
        "worth syncing there: notes, reports, generated artifacts and other "
        "deliverables are fine. Never put intermediate or build files there — no "
        "`node_modules`, Python virtualenvs or package caches, build output, or "
        "scratch clones; keep those outside the workspace.\n"
        f"- The rest of `{data_dir}` holds yuki-conductor's own system files "
        "(the live database, daemon logs, `.env`). They aren't meant for the user in "
        "normal use; don't add your own files there.\n"
        f"- `{secrets}` holds credentials, one per file. Store any credential "
        "there, never in the workspace, and never echo a secret's contents in "
        "your replies."
    )


_TIER_HEADINGS = {
    Tier.YUKI: "## yuki-conductor capabilities (always available)",
    Tier.PROJECT: "## This project: {cwd}",
    Tier.ALWAYS: "## Always available",
    Tier.USER: "## Your other skills",
}


def _render_skills(resolved: list[Skill], cwd: Path | str | None) -> list[str]:
    """Render resolved skills as grouped markdown sections."""
    lines: list[str] = []
    for tier in Tier:
        group = [s for s in resolved if s.tier is tier]
        if not group:
            continue
        lines.append("")
        lines.append(_TIER_HEADINGS[tier].format(cwd=cwd))
        for skill in group:
            lines.append(
                f"- `{skill.name}` — {skill.description}" if skill.description else f"- `{skill.name}`"
            )
    return lines


def _workspace_prompt() -> str | None:
    """Read the optional personal prompt appended to every spawned session.

    Lives in the workspace (outside the repo), so it can carry guidance for
    private capabilities — internal CLIs, MCP servers — without any of that
    landing in git.
    """
    if not SYSTEM_PROMPT_FILE.is_file():
        return None
    text = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8").strip()
    if not text:
        return None
    logger.info("Appending workspace system prompt from %s", SYSTEM_PROMPT_FILE)
    return text


def _conversation_section(conversation_key: str | None) -> list[str]:
    """Tell the session which conversation it is speaking into.

    Without this the `yuki-conductor-send` skill has no way to address the
    thread it was spawned from — a cron run or background agent could only
    open a brand-new conversation. Callers pass a key only when `/api/push`
    can route back to it.
    """
    if not conversation_key:
        return []
    return [
        "",
        "## Your conversation",
        "",
        f"You are running inside conversation `{conversation_key}`. To send the "
        "user a message or file outside your normal reply (progress on a long "
        "task, a follow-up after this turn ends), use the `yuki-conductor-send` "
        "skill with this id.",
    ]


# Must match what `taskboard.pr_watcher` filters on: the agent may post to
# GitHub as the user's own account, so authorship can't tell its comments apart.
GITHUB_AGENT_MARKER = "<!-- yuki-conductor:agent -->"


def _taskboard_section(task_id: int | None) -> list[str]:
    """Tell a taskboard run what it's working on and how to report back."""
    if task_id is None:
        return []
    return [
        "",
        "## Taskboard",
        "",
        f"You are working on taskboard task #{task_id}, unattended: nobody is "
        "watching this turn, and nobody can answer a question mid-turn. Use the "
        "`yuki-conductor-task` skill to work with the board; `yuki-conductor task "
        "show` prints your task and its full comment timeline.",
        "",
        "- If you are blocked or need a decision, run `yuki-conductor task ask "
        "\"<question>\"` and then end your turn. Do not wait for an answer; the "
        "user's reply starts your next turn.",
        "- If you open a pull request, register it with `yuki-conductor task pr "
        "<url>`. The board follows it: review comments come back to you as a new "
        "turn, and merging it finishes the task.",
        "- If the task is complete and needs no PR or review, run `yuki-conductor "
        "task done`; it moves to Done when your turn ends.",
        "- Post progress worth keeping with `yuki-conductor task comment`.",
        "- Your final response is posted to the task as a comment, so make it a "
        "summary of what you did and what is left.",
        "- Everything you post to GitHub (PR description, PR comments, review "
        "replies) must end with this footer, exactly:",
        "",
        f"  _🤖 Posted by yuki-conductor agent (task #{task_id})_",
        f"  {GITHUB_AGENT_MARKER}",
    ]


def system_prompt(
    plugin_dirs: list[str] | None = None,
    cwd: Path | str | None = None,
    conversation_key: str | None = None,
    task_id: int | None = None,
) -> str:
    """Build the ``--append-system-prompt`` text for a spawned session.

    Rebuilds the available-skills listing a headless run never gets, grouped by
    tier so the model can tell yuki-conductor's own capabilities from the ones
    that merely happen to be installed. The workspace prompt is appended last.
    """
    resolved = resolve_skills(cwd=cwd, plugin_dirs=plugin_dirs)

    lines = [
        f"{_INTRO}\n\n{_SKILLS_INTRO}\n\n{_ATTACHMENTS}\n\n{_data_dirs()}",
        *_render_skills(resolved, cwd),
        *_conversation_section(conversation_key),
        *_taskboard_section(task_id),
    ]
    return _finish("\n".join(lines), cwd)


def core_prompt(
    conversation_key: str | None = None,
    task_id: int | None = None,
    cwd: Path | str | None = None,
) -> str:
    """The part of the system prompt every harness needs, without skills.

    Harnesses that list skills natively (pi) get only this: the attachment tag
    contract, the conversation id for `yuki-conductor send`, the workspace
    prompt and the project's instructions. Without it, file replies and pushes
    break.
    """
    lines = [
        f"{_INTRO}\n\n{_ATTACHMENTS}\n\n{_data_dirs()}",
        *_conversation_section(conversation_key),
        *_taskboard_section(task_id),
    ]
    return _finish("\n".join(lines), cwd)


_CODEX_SKILLS_INTRO = (
    "Besides your own skills, these are available. Each is a directory with a "
    "`SKILL.md`: when a request matches a skill's description, read that file "
    "and follow it."
)


def codex_prompt(
    plugin_dirs: list[str] | None = None,
    cwd: Path | str | None = None,
    conversation_key: str | None = None,
    task_id: int | None = None,
) -> str:
    """The developer instructions for a Codex run.

    Codex lists its own skills (`~/.codex/skills`), but has no `--plugin-dir`
    and doesn't read `.claude/skills`, so yuki-conductor's plugin skills and
    the project's are listed here by path, the way Codex lists its own.
    """
    resolved = [
        s for s in resolve_skills(cwd=cwd, plugin_dirs=plugin_dirs)
        if s.tier in (Tier.YUKI, Tier.PROJECT)
    ]
    lines = [f"{_INTRO}\n\n{_ATTACHMENTS}\n\n{_data_dirs()}"]
    if resolved:
        lines.extend(["", "## yuki-conductor skills", "", _CODEX_SKILLS_INTRO, ""])
        lines.extend(
            f"- `{s.name}` ({s.source / 'SKILL.md'}) — {s.description}" for s in resolved
        )
    lines.extend([*_conversation_section(conversation_key), *_taskboard_section(task_id)])
    return _finish("\n".join(lines), cwd)


def _project_instructions(cwd: Path | str | None) -> str | None:
    """The instructions configured for the project `cwd` is in, rendered."""
    if cwd is None:
        return None
    project = ProjectStore().for_cwd(str(cwd))
    if project is None or not project["instructions"].strip():
        return None
    logger.info("Appending project instructions for %s", project["name"])
    return (
        f"## Project instructions: {project['name']}\n\n"
        f"{project['instructions'].strip()}"
    )


def _finish(prompt: str, cwd: Path | str | None) -> str:
    """Append the workspace prompt, then the project's instructions."""
    extras = [x for x in (_workspace_prompt(), _project_instructions(cwd)) if x]
    return "\n\n".join([prompt, *extras])
