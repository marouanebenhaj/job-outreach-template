"""Minimal robots.txt parser with Google-style matching ('*' and '$' wildcards, longest match wins,
Allow wins ties). urllib.robotparser does not support wildcards, which several job sites use."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[tuple[bool, str]] = field(default_factory=list)  # (allow, pattern)


class Robots:
    def __init__(self, text: str | None, allow_all: bool = False, disallow_all: bool = False):
        self.allow_all = allow_all
        self.disallow_all = disallow_all
        self.groups: list[_Group] = self._parse(text or "") if text else []

    @staticmethod
    def _parse(text: str) -> list[_Group]:
        groups: list[_Group] = []
        current: _Group | None = None
        last_was_agent = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, _, value = line.partition(":")
            key = key.strip().lower()
            value = value.strip()
            if key == "user-agent":
                if current is None or not last_was_agent:
                    current = _Group()
                    groups.append(current)
                current.agents.append(value.lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if current is None:
                continue
            if key == "allow" and value:
                current.rules.append((True, value))
            elif key == "disallow" and value:
                current.rules.append((False, value))
            # empty Disallow = allow everything; other keys (sitemap, crawl-delay, content-signal) ignored
        return groups

    def _group_for(self, user_agent: str) -> _Group | None:
        ua = user_agent.lower()
        product = ua.split("/", 1)[0].strip()
        best, best_len = None, -1
        star = None
        for g in self.groups:
            for a in g.agents:
                if a == "*":
                    star = star or g
                elif a and product.startswith(a) and len(a) > best_len:
                    best, best_len = g, len(a)
        return best or star

    @staticmethod
    def _pattern_regex(pattern: str) -> re.Pattern[str]:
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        rx = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
        return re.compile("^" + rx + ("$" if anchored else ""))

    def can_fetch(self, user_agent: str, url: str) -> bool:
        if self.disallow_all:
            return False
        if self.allow_all or not self.groups:
            return True
        group = self._group_for(user_agent)
        if group is None:
            return True
        parts = urlsplit(url)
        target = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
        best_len, verdict = -1, True
        for allow, pattern in group.rules:
            if self._pattern_regex(pattern).match(target):
                plen = len(pattern)
                if plen > best_len or (plen == best_len and allow):
                    best_len, verdict = plen, allow
        return verdict
