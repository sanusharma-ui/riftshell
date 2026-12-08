"""ai/runtime/local_fallbacks.py - Fast offline workspace inspection & shortcut routing."""
from __future__ import annotations

import re
from typing import Any

from ai.actions import AgentAction


class LocalFallbackMixin:
    """Offline heuristics for workspace file inspection, greetings, and offline mode."""

    def _fallback_plan(self: Any, user_text: str) -> AgentAction:
        text = user_text.strip()
        lowered = text.lower()
        words = lowered.split()
        first_word = words[0] if words else ""
        command_names = {name.lower() for name in self.command_names}

        if not text:
            return AgentAction(
                action="respond",
                message="Tell me what you need. I can answer questions, explain things, or run RiftShell commands when you ask for computer work.",
            )

        if self._is_greeting(lowered):
            if self._model_routing_enabled():
                return AgentAction(action="respond", message="")
            return AgentAction(
                action="respond",
                message="Hello. I am Orbit, your RiftShell workspace assistant. How can I help today?",
            )

        if self._is_simple_general_question(lowered):
            if self._model_routing_enabled():
                return AgentAction(action="respond", message="")
            return AgentAction(action="respond", message=self._answer_simple_general_question(lowered))

        if self._asks_where_output_is(lowered):
            return AgentAction(
                action="respond",
                message=(
                    "Command output appears in the active terminal panel. I also post a completion note here in Orbit. "
                    "If you want, ask me to explain or summarize the latest terminal output."
                ),
            )

        if getattr(self, "knowledge_brain", None) and not self._execute_mode:
            brain = self.knowledge_brain
            if brain.is_task_feasibility_query(text):
                guidance = brain.formulate_guidance(text)
                if guidance:
                    return AgentAction(action="respond", message=guidance)

        local_action = self._route_workspace_request(text, lowered)
        if local_action is not None:
            return local_action

        if lowered.startswith("/cmd "):
            return AgentAction(action="shell", command=text[5:].strip(), message="I will run the requested RiftShell command.")

        if len(words) == 1 and first_word in command_names:
            return AgentAction(action="shell", command=text, message="I will run that RiftShell command.")

        if not self._model_routing_enabled():
            return self._offline_response(text)
        return AgentAction(action="respond", message="")

    @staticmethod
    def _shell(command: str, message: str) -> AgentAction:
        return AgentAction(action="shell", command=command, message=message)

    @staticmethod
    def _inspect(paths: list[str], objective: str, message: str) -> AgentAction:
        return AgentAction(
            action="inspect",
            paths=paths,
            objective=objective,
            message=message,
        )

    def _route_workspace_request(self: Any, text: str, lowered: str) -> AgentAction | None:
        normalized = re.sub(r"\s+", " ", lowered).strip(" .?!")

        analysis_intent = bool(
            re.search(
                r"\b(?:analy[sz]e|explain|fix|improve|review|understand|bugs?|summarize|describe|overview)\b",
                normalized,
            )
        )
        project_overview_intent = bool(
            not re.search(r"\b(?:riftshell|orbit)\b", normalized)
            and (
                re.search(
                    r"\b(?:tell\s+me\s+about|what\s+(?:is|does)|explain|summarize|describe|overview\s+of|review|analy[sz]e)\b.*"
                    r"\b(?:this|my|our|current|the)\s+(?:project|repo|repository|codebase|workspace|folder|directory|app|application)\b",
                    normalized,
                )
                or re.search(
                    r"\b(?:is|iss|ye|yeh|apne|mere)\s+(?:project|repo|codebase|folder)\b.*\b(?:batao|samjhao|explain|kya\s+hai|kya\s+karta)\b",
                    normalized,
                )
            )
        )
        mentioned_files = re.findall(
            r"(?<![\w])([\w.\\/-]+\.[a-zA-Z0-9]{1,12})(?![\w])",
            text,
        )
        if analysis_intent and re.search(r"\breadme\b", normalized) and not mentioned_files:
            mentioned_files = ["README.md"]
        if analysis_intent and mentioned_files:
            return self._inspect(
                mentioned_files,
                text,
                "I will inspect the requested file and analyze it without printing raw content to the terminal.",
            )
        if project_overview_intent or (
            analysis_intent
            and re.search(r"\b(?:codebase|project|repository|repo|structure|workspace)\b", normalized)
            and not re.search(r"\b(?:project\s+management|a\s+project|any\s+project)\b", normalized)
        ):
            return self._inspect(
                ["."],
                text,
                "I will inspect the workspace structure and relevant files before answering.",
            )

        _CODE_WRITE_VERBS = (
            r"(?:write|add|append|put|insert|generate|update|build|place|code|create|make|save|paste|edit|modify"
            r"|bana|banao|likho|likhe|likh|daal|daalo)"
        )
        _CODE_NOUNS = (
            r"(?:code|codes|content|contents|html|css|javascript|js|typescript|ts|python|py|script|scripts"
            r"|program|programs|page|pages|app|application|website|component|components|function|functions|class|classes"
            r"|style|styles|markup|template|templates|snippet|snippets|logic|calculator|todo|login|form|dashboard|portfolio)"
        )
        _CODE_PREPS = r"(?:in(?:to|side)?|to|for|at|me(?:in)?|ke\s+andar)"

        if mentioned_files and not analysis_intent and re.search(rf"\b{_CODE_WRITE_VERBS}\b", normalized):
            targets = list(dict.fromkeys(mentioned_files))
            joined = ", ".join(targets)
            return self._inspect(
                targets,
                f"Write/generate code for {joined} as requested: {text}",
                "I will inspect the target and prepare the code changes for your review.",
            )

        if not mentioned_files and re.search(
            r"\b(?:kisi\s+file|file)\s+(?:me(?:in)?|ke\s+andar)\s+code\b|\bcode\s+(?:in|into|to)\s+(?:a|some)\s+file\b",
            normalized,
        ):
            return AgentAction(
                action="respond",
                message="Please tell me which file you would like me to write code in (for example: `index.html me code likho`).",
            )

        code_write_match = re.match(
            rf"(?:please\s+)?{_CODE_WRITE_VERBS}\s+"
            rf"(?:a\s+|an?\s+|the\s+|some\s+|complete\s+|beautiful\s+)?"
            rf"(?:{_CODE_NOUNS}\s+)?"
            rf"(?:(?:a\s+|an?\s+|the\s+|some\s+|complete\s+|beautiful\s+)?{_CODE_NOUNS}\s+)?"
            rf"{_CODE_PREPS}\s+"
            rf"(?:the\s+|a\s+|file\s+)?(.+)$",
            text,
            flags=re.IGNORECASE,
        )
        if code_write_match:
            targets = (
                list(dict.fromkeys(mentioned_files))
                if mentioned_files
                else [code_write_match.group(1).strip().strip("'\"")]
            )
            joined = ", ".join(targets)
            return self._inspect(
                targets,
                f"Write/generate code for {joined} as requested: {text}",
                "I will inspect the target and prepare the code changes for your review.",
            )

        code_create_match = re.match(
            r"(?:please\s+)?(?:create|make|build|bana|banao)\s+"
            r"(?:a\s+|an?\s+|the\s+|some\s+|one\s+|beautiful\s+)?"
            r"(?:[\w\s]+?)\s+"
            r"(?:in(?:to|side)?|at)\s+"
            r"(?:the\s+|a\s+|file\s+)?(\S+\.\w{1,12})(?:\s|$)",
            text,
            flags=re.IGNORECASE,
        )
        if code_create_match:
            target = code_create_match.group(1).strip().strip("'\"")
            return self._inspect(
                [target],
                f"Write/generate code for {target} as requested: {text}",
                "I will inspect the target and prepare the code changes for your review.",
            )

        hinglish_match = re.match(
            r"(?:please\s+)?"
            r"(\S+\.\w{1,12})\s+"
            r"(?:file\s+)?(?:me(?:in)?|ke\s+andar)\s+"
            r".+?(?:likho|likhe|daal(?:o)?|add\s+karo|bana(?:o)?|likh\s+do|generate\s+karo)",
            text,
            flags=re.IGNORECASE,
        )
        if hinglish_match:
            target = hinglish_match.group(1).strip().strip("'\"")
            return self._inspect(
                [target],
                f"Write/generate code for {target} as requested: {text}",
                "I will inspect the target and prepare the code changes for your review.",
            )

        if (
            mentioned_files
            and not analysis_intent
            and re.search(
                r"\b(?:write|add|put|insert|generate|update|build|create|make|bana|banao|likho|daal)\b",
                normalized,
            )
            and re.search(
                r"\b(?:code|content|html|css|javascript|js|python|script|program"
                r"|page|app|website|component|function|template|calculator"
                r"|todo|login|form|dashboard|portfolio)\b",
                normalized,
            )
        ):
            return self._inspect(
                mentioned_files,
                f"Write/generate code as requested: {text}",
                "I will inspect the target and prepare the code changes for your review.",
            )

        if "screenshot" in normalized or "screen shot" in normalized or ("screen" in normalized and "photo" in normalized):
            return AgentAction(action="screenshot", message="I will capture a screenshot.")

        if match := re.match(r"(?:please\s+)?(?:execute|run)\s+(?:the\s+)?(.+?)(?:\s+command)?$", text, flags=re.IGNORECASE):
            requested = match.group(1).strip()
            routed = self._route_workspace_request(requested, requested.lower())
            if routed is not None:
                return routed
            if requested.split(maxsplit=1)[0].lower() in {name.lower() for name in self.command_names}:
                return self._shell(requested, "I will run the requested RiftShell command.")

        if normalized in {"help", "commands", "command list", "show commands", "list commands"}:
            return self._shell("help", "I will show the available RiftShell commands.")
        if normalized in {
            "where", "pwd", "where am i", "where we are", "where are we", "current directory",
            "current folder", "working directory", "show current directory", "show current folder",
            "what folder am i in", "what directory am i in", "show my location",
        }:
            return self._shell("where", "I will show the current workspace directory.")
        if re.fullmatch(r"(?:show|display)(?:\s+me)?\s+(?:the\s+)?(?:current|working)\s+(?:directory|folder)", normalized):
            return self._shell("where", "I will show the current workspace directory.")
        if normalized in {
            "ls", "dir", "files", "list files", "show files", "display files", "show me the files",
            "list the files", "what files are here", "what is in this folder", "what's in this folder",
            "show folder contents", "list folder contents",
        }:
            return self._shell("files", "I will list the files and folders in the current directory.")
        if normalized in {"folders", "list folders", "show folders", "show directories", "list directories", "only folders"}:
            return self._shell("folders", "I will list the folders in the current directory.")
        if normalized in {"up", "go up", "go back", "parent folder", "go to parent folder"}:
            return self._shell("up", "I will move to the parent directory.")
        if normalized in {"home", "go home", "go to home folder", "go to my home folder"}:
            return self._shell("home", "I will open your home directory in this session.")

        if match := re.match(r"(?:go to|change to|switch to|open directory|navigate to)\s+(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"cd {match.group(1).strip()}", "I will change this session to the requested directory.")
        if match := re.match(r"(?:create|make|new)\s+(?:a\s+)?(?:folder|directory)\s+(?:named\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"makefolder {match.group(1).strip()}", "I will create the requested folder.")
        if match := re.match(r"(?:create|make|new)\s+(?:an?\s+)?file\s+(?:named\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"makefile {match.group(1).strip()}", "I will create the requested file.")

        if match := re.match(r"(?:show|list|display)\s+(?:all\s+)?(.+?)\s+files?$", text, flags=re.IGNORECASE):
            kind = match.group(1).strip().lower()
            extensions = {
                "python": "py", "py": "py", "javascript": "js", "typescript": "ts",
                "json": "json", "markdown": "md", "text": "txt", "image": "png",
            }
            if extension := extensions.get(kind):
                return self._shell(f"files | filter {extension}", f"I will show the {kind} files in the current directory.")

        if match := re.match(r"(?:find|search)\s+(?:text\s+)?['\"](.+?)['\"]\s+(?:in|inside)\s+(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"findtext {match.group(1).strip()} {match.group(2).strip()}", "I will search that file for the requested text.")

        if re.search(r"\b(?:list|show|display|get)\b.*\b(?:active|open|running)?\s*windows\b", normalized) or normalized in {
            "windows", "open windows", "active windows", "windows list", "list windows", "running windows",
        }:
            return self._shell("windows list", "I will show the open application windows.")
        if match := re.match(r"(?:focus|switch to|bring up|samne lao)\s+(?:the\s+)?(?:window\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"windows focus {match.group(1).strip()}", f"I will focus the {match.group(1).strip()} window.")
        if match := re.match(r"(?:minimize)\s+(?:the\s+)?(?:window\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"windows minimize {match.group(1).strip()}", f"I will minimize the {match.group(1).strip()} window.")
        if match := re.match(r"(?:maximize)\s+(?:the\s+)?(?:window\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"windows maximize {match.group(1).strip()}", f"I will maximize the {match.group(1).strip()} window.")
        if match := re.match(r"(?:close)\s+(?:the\s+)?(?:window\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"windows close {match.group(1).strip()}", f"I will close the {match.group(1).strip()} window after your approval.")

        if normalized in {"click center", "click centre", "click middle", "click center of screen"} or "click on the centre of screen" in normalized or "click on the center of screen" in normalized:
            return self._shell("mouse click center", "I will click at the center of the screen.")
        if match := re.match(r"(?:mouse\s+)?click\s+(?:at\s+)?(\d+)\s+(\d+)$", normalized):
            return self._shell(f"mouse click {match.group(1)} {match.group(2)}", f"I will click at coordinates ({match.group(1)}, {match.group(2)}).")
        if normalized in {"click", "mouse click", "left click", "click screen", "screen click"}:
            return self._shell("mouse click", "I will click at the current mouse position.")
        if normalized in {"double click", "doubleclick"}:
            return self._shell("mouse double_click", "I will double-click at the current mouse position.")
        if normalized in {"right click", "rightclick"}:
            return self._shell("mouse right_click", "I will right-click at the current mouse position.")
        if match := re.match(r"(?:scroll\s+down|mouse\s+scroll\s+down)(?:\s+(\d+))?$", normalized):
            amount = int(match.group(1) or 300)
            return self._shell(f"mouse scroll -{amount}", f"I will scroll down by {amount} units.")
        if match := re.match(r"(?:scroll\s+up|mouse\s+scroll\s+up)(?:\s+(\d+))?$", normalized):
            amount = int(match.group(1) or 300)
            return self._shell(f"mouse scroll {amount}", f"I will scroll up by {amount} units.")
        if match := re.match(r"(?:please\s+)?(?:press|hit)\s+(?:the\s+)?(enter|tab|escape|esc|space|backspace|up|down|left|right)(?:\s+key)?$", normalized):
            return self._shell(f"keyboard press {match.group(1)}", f"I will press the {match.group(1)} key.")

        if match := re.match(r"(?:browser\s+)?search\s+(?:for\s+)?['\"]?(.+?)['\"]?(?:\s+on\s+google|\s+in\s+browser)?$", text, flags=re.IGNORECASE):
            query = match.group(1).strip()
            if not any(f in normalized for f in ["file", "folder", "directory", ".txt", ".py", ".md"]):
                return self._shell(f"browser search {query}", f"I will search the web for {query}.")

        if match := re.match(r"(?:open|launch)\s+(?:the\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"open {match.group(1).strip()}", "I will open the requested file or folder.")
        if match := re.match(r"(?:show|read|display)\s+(?:the\s+)?first\s+(\d+)\s+lines?\s+(?:of|from)\s+(?:the\s+)?(?:file\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"head {match.group(2).strip()} {match.group(1)}", "I will show the requested first lines of the file.")
        if match := re.match(r"(?:show|read|display)\s+(?:the\s+)?last\s+(\d+)\s+lines?\s+(?:of|from)\s+(?:the\s+)?(?:file\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"tail {match.group(2).strip()} {match.group(1)}", "I will show the requested last lines of the file.")
        if match := re.match(r"(?:count|show)\s+(?:the\s+)?(?:lines|words|characters|stats)\s+(?:in|of)\s+(?:the\s+)?(?:file\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"wc {match.group(1).strip()}", "I will count the file's lines, words, and characters.")

        if match := re.match(r"read\s+(?:the\s+)?(?:contents?\s+of\s+)?(?:file\s+)?(.+)$", text, flags=re.IGNORECASE):
            target = match.group(1).strip()
            is_compound_action = bool(
                self._model_routing_enabled()
                and re.search(
                    r"\s+\b(?:and|then|aur|phir)\s+(?:also\s+)?(?:run|execute|test|check|fix|update|edit|write|verify|delete|commit|push|chala\w*|kar\w*)\b",
                    target,
                    flags=re.IGNORECASE,
                )
            )
            if not is_compound_action:
                if re.search(r"\breadme\b", target, flags=re.IGNORECASE) and not re.search(r"\breadme\.[a-z0-9]+\b", target, flags=re.IGNORECASE):
                    target = "README.md"
                incomplete_targets = {"files", "folders", "directory", "current directory", "current folder", "first lines", "last lines"}
                if re.fullmatch(r"(?:the\s+)?(?:first|last)\s+\d+\s+lines?", target, flags=re.IGNORECASE):
                    return AgentAction(action="respond", message="Please tell me which file you would like me to inspect.")
                if target and target.lower() not in incomplete_targets:
                    return self._inspect(
                        [target],
                        f"Read and explain {target}",
                        "I will read the file privately and explain it here.",
                    )

        if match := re.match(r"(?:show|display)\s+(?:the\s+)?(?:contents?\s+of|file)\s+(.+)$", text, flags=re.IGNORECASE):
            target = match.group(1).strip()
            return self._inspect(
                [target],
                text,
                "I will inspect the requested file and respond in the Orbit panel.",
            )

        if match := re.match(r"(?:which|where is)\s+(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"which {match.group(1).strip()}", "I will locate the requested executable.")
        if match := re.match(r"(?:find|search for|look for)\s+(?:a\s+)?(?:file|folder|directory)?\s*['\"]?(.+?)['\"]?$", text, flags=re.IGNORECASE):
            query = match.group(1).strip()
            if query:
                return self._shell(f"search {query}", "I will search for matching files and folders.")
        if match := re.match(r"(?:copy|duplicate)\s+(.+?)\s+(?:to|into)\s+(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"duplicate {match.group(1).strip()} {match.group(2).strip()}", "I will copy the requested item.")
        if match := re.match(r"(?:move|shift)\s+(.+?)\s+(?:to|into)\s+(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"shift {match.group(1).strip()} {match.group(2).strip()}", "I will move the requested item after your approval.")
        if match := re.match(r"(?:rename)\s+(.+?)\s+(?:to|as)\s+(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"rename {match.group(1).strip()} {match.group(2).strip()}", "I will rename the requested item after your approval.")
        if match := re.match(r"(?:delete|remove)\s+(?:the\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"delete confirm {match.group(1).strip()}", "I will delete the requested item only after your approval and the built-in safety confirmation.")

        direct_map = {
            "processes": ("processes", "I will show the running processes."),
            "show processes": ("processes", "I will show the running processes."),
            "list processes": ("processes", "I will show the running processes."),
            "running processes": ("processes", "I will show the running processes."),
            "running tasks": ("processes", "I will show the running processes."),
            "tasklist": ("processes", "I will show the running processes."),
            "what is running": ("processes", "I will show the running processes."),
            "system": ("system", "I will show the system information."),
            "system info": ("system", "I will show the system information."),
            "system information": ("system", "I will show the system information."),
            "computer info": ("system", "I will show the system information."),
            "show system info": ("system", "I will show the system information."),
            "network": ("network", "I will show the network information."),
            "network info": ("network", "I will show the network information."),
            "network information": ("network", "I will show the network information."),
            "show network info": ("network", "I will show the network information."),
            "ip": ("ip", "I will show the IP configuration."),
            "ipconfig": ("ip", "I will show the IP configuration."),
            "ip address": ("ip", "I will show the IP configuration."),
            "show ip": ("ip", "I will show the IP configuration."),
            "network config": ("ip", "I will show the IP configuration."),
            "network configuration": ("ip", "I will show the IP configuration."),
            "connections": ("netstat", "I will show the active network connections."),
            "network connections": ("netstat", "I will show the active network connections."),
            "netstat": ("netstat", "I will show the active network connections."),
            "active connections": ("netstat", "I will show the active network connections."),
            "memory": ("memory", "I will show current memory usage."),
            "ram": ("memory", "I will show current memory usage."),
            "ram usage": ("memory", "I will show current memory usage."),
            "memory usage": ("memory", "I will show current memory usage."),
            "uptime": ("uptime", "I will show the system uptime."),
            "system uptime": ("uptime", "I will show the system uptime."),
            "how long has the computer been on": ("uptime", "I will show the system uptime."),
            "drives": ("drives", "I will show the available drives."),
            "show drives": ("drives", "I will show the available drives."),
            "list drives": ("drives", "I will show the available drives."),
            "disk": ("disk", "I will show the available disk space for the current directory."),
            "disk space": ("disk", "I will show the available disk space for the current directory."),
            "disk usage": ("disk", "I will show the available disk space for the current directory."),
            "show disk space": ("disk", "I will show the available disk space for the current directory."),
            "show disk usage": ("disk", "I will show the available disk space for the current directory."),
            "path": ("path", "I will show the active PATH value."),
            "show path": ("path", "I will show the active PATH value."),
            "environment path": ("path", "I will show the active PATH value."),
            "environment": ("env", "I will show the environment variables."),
            "environment variables": ("env", "I will show the environment variables."),
            "show environment variables": ("env", "I will show the environment variables."),
            "history": ("history", "I will show this terminal session's command history."),
            "command history": ("history", "I will show this terminal session's command history."),
            "show history": ("history", "I will show this terminal session's command history."),
            "time": ("now", "I will show the current time."),
            "current time": ("now", "I will show the current time."),
            "what time is it": ("now", "I will show the current time."),
            "show time": ("now", "I will show the current time."),
            "date": ("today", "I will show today's date."),
            "today": ("today", "I will show today's date."),
            "current date": ("today", "I will show today's date."),
            "show date": ("today", "I will show today's date."),
            "who am i": ("me", "I will show the signed-in user."),
            "current user": ("me", "I will show the signed-in user."),
            "show current user": ("me", "I will show the signed-in user."),
            "my username": ("me", "I will show the signed-in user."),
            "computer name": ("pc", "I will show the computer name."),
            "pc name": ("pc", "I will show the computer name."),
            "machine name": ("pc", "I will show the computer name."),
            "show pc name": ("pc", "I will show the computer name."),
            "version": ("version", "I will show the RiftShell version."),
            "shell version": ("version", "I will show the RiftShell version."),
            "riftshell version": ("version", "I will show the RiftShell version."),
            "plugins": ("plugins", "I will show the installed plugin status."),
            "show plugins": ("plugins", "I will show the installed plugin status."),
            "list plugins": ("plugins", "I will show the installed plugin status."),
            "plugin status": ("plugins", "I will show the installed plugin status."),
            "git status": ("gstatus", "I will show the Git working tree status."),
            "git branches": ("gbranch", "I will show the Git branches."),
            "git log": ("glog", "I will show the recent Git commit history."),
            "git diff": ("gdiff", "I will show the unstaged Git changes."),
            "git remotes": ("gremote", "I will show the configured Git remotes."),
        }
        if normalized in direct_map:
            cmd, msg = direct_map[normalized]
            return self._shell(cmd, msg)

        if match := re.match(r"(?:calculate|calc|what is)\s+([\d\s+*/().%-]+)$", normalized):
            return self._shell(f"calc {match.group(1).strip()}", "I will calculate that expression.")
        if match := re.match(r"(?:ping)\s+(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"ping {match.group(1).strip()}", "I will ping the requested host.")
        if match := re.match(r"(?:hash|checksum)\s+(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"hash {match.group(1).strip()}", "I will generate a hash for the requested text or file.")
        if match := re.match(r"(?:download)\s+(https?://\S+)(?:\s+(?:as|to)\s+(.+))?$", text, flags=re.IGNORECASE):
            filename = f" {match.group(2).strip()}" if match.group(2) else ""
            return self._shell(f"download {match.group(1)}{filename}", "I will download the requested file after your approval.")
        if match := re.match(r"(?:show|display)\s+(?:a\s+)?tree(?:\s+of)?\s*(.*)$", text, flags=re.IGNORECASE):
            suffix = match.group(1).strip()
            return self._shell(f"tree {suffix}".strip(), "I will show the directory tree.")
        if match := re.match(r"(?:switch|change|set)\s+(?:the\s+)?theme\s+(?:to\s+)?(.+)$", text, flags=re.IGNORECASE):
            return self._shell(f"theme {match.group(1).strip()}", "I will switch the workspace theme.")

        return None

    def _is_greeting(self, lowered: str) -> bool:
        cleaned = re.sub(r"[^a-z0-9\s]", "", lowered).strip()
        words = cleaned.split()
        if not words:
            return False
        greetings = {"hello", "hi", "hey", "hii", "helo", "namaste", "namaskar", "salam", "yo"}
        if cleaned in greetings:
            return True
        return words[0] in greetings and len(words) <= 3

    @staticmethod
    def _asks_where_output_is(lowered: str) -> bool:
        normalized = re.sub(r"[^a-z0-9\s]", "", lowered)
        return bool(
            re.search(r"\bwhere\s+(?:is|did)\s+(?:the\s+)?(?:output|result|response)\b", normalized)
            or re.search(r"\b(?:show|see|find)\s+(?:the\s+)?(?:output|result)\b", normalized)
        )

    def _is_simple_general_question(self, lowered: str) -> bool:
        return bool(
            re.search(r"\bhow\s+many\s+continents\b", lowered)
            or re.search(r"\bcontinents\s+(are|in)\b", lowered)
        )

    def _answer_simple_general_question(self, lowered: str) -> str:
        if "continent" in lowered:
            return "There are 7 continents: Asia, Africa, North America, South America, Antarctica, Europe, and Australia/Oceania."
        return "I can answer that, but I need the question to be a little clearer."

    def _offline_response(self: Any, text: str) -> AgentAction:
        if (
            getattr(self, "knowledge_brain", None)
            and not self._execute_mode
            and self.knowledge_brain.is_task_feasibility_query(text)
        ):
            guidance = self.knowledge_brain.formulate_guidance(text)
            if guidance:
                return AgentAction(action="respond", message=guidance)
        return AgentAction(
            action="respond",
            message=(
                "I can help with the built-in RiftShell workspace requests locally. "
                "For broader reasoning and more complex phrasing, open Workspace Settings "
                "(Ctrl+,) to add an OpenAI, Groq, or Gemini API key, or select a local Ollama model. "
                "You can also use the Command Explorer to browse every available command."
            ),
        )
