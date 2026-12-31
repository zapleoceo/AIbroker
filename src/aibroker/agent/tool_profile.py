"""What a run may use, by its role: the ONE place for every subscription (docs/agent-runs.md, "Tool profiles").

An adapter only translates the groups into the flags of its own CLI. A new subscription or a new account
reads the same table; to give or take a tool, change the table here.
"""
from __future__ import annotations

from enum import StrEnum

from aibroker.agent.adapter import AgentRunSpec


class Tools(StrEnum):
    COMMANDS = "commands"          # shell and code
    BROWSER = "browser"            # browser and computer control
    APPS = "apps"                  # connectors of the subscription's account
    IMAGES = "images"              # making pictures
    SKILLS = "skills"              # the catalog of plugins and skills
    HELPERS = "helpers"            # sub-agents, goals, tool suggestions
    MEMORY = "memory"              # the CLI's own memory and hooks
    VIEW = "view"                  # opening an attached picture
    NETWORK = "network"            # outbound access of the commands
    OFFICE = "office"              # the Vera hub, or the Office as a connector


PUBLIC: frozenset[Tools] = frozenset()                 # text for people outside
TEXT = PUBLIC | {Tools.VIEW}                           # PM, dispatcher, QA, triage: words in, words out
ORDINARY = frozenset(Tools) - {Tools.NETWORK, Tools.OFFICE}     # a job that may draw or run a command
DEVELOPER = frozenset(Tools) - {Tools.SKILLS}

# The Office tools a developer needs when it enters the Office through a connector, as DOT: reading only.
# `hello` is the entry: without its `instance` the Office answers no reading call. event_get reads personal mail.
OFFICE_READ_TOOLS = ("hello", "task_get", "task_list", "room_tasks", "room_task_history",
                     "room_task_changes", "room_task_questions", "room_history", "room_message_get")


def tools_of(run: AgentRunSpec) -> frozenset[Tools]:
    if run.stepan_public:
        return PUBLIC
    if run.no_shell:
        return TEXT
    return DEVELOPER if run.executor_project else ORDINARY
