"""Проверка прав на `data/` сравнивает SID, а не локализованные имена групп.

PowerShell 5.1 пишет в канал кодировкой OEM, а Python читал её как ANSI:
«BUILTIN\\Пользователи» приходило кракозябрами, не совпадало с набором имён, и
`doctor` объявлял «широких групп нет» при открытом доступе к биометрии (ревью
2026-10-26). SID одинаков на любой локали и всегда ASCII.
"""

from __future__ import annotations

from photoorg import doctor


def test_broad_groups_are_found_by_sid(config, monkeypatch):
    config.storage.root.mkdir(parents=True, exist_ok=True)
    commands = []

    def powershell(command, timeout=30):
        commands.append(command)
        return 0, "S-1-5-32-544\nS-1-5-18\nS-1-5-32-545\nS-1-5-11\n"

    monkeypatch.setattr(doctor, "_powershell", powershell)
    check = doctor._check_acl(config)

    assert check.status == doctor.WARN
    assert check.details["identities"] == ["BUILTIN\\Users",
                                           "NT AUTHORITY\\Authenticated Users"]
    assert "SecurityIdentifier" in commands[0]


def test_only_owner_and_system_is_ok(config, monkeypatch):
    config.storage.root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(doctor, "_powershell",
                        lambda command, timeout=30: (0, "S-1-5-32-544\nS-1-5-18\n"))

    assert doctor._check_acl(config).status == doctor.OK
