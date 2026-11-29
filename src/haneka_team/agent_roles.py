"""User-owned Agent role cards with event-sourced persona and skill profiles."""
from __future__ import annotations

import uuid

from .events import EventStore


class AgentRoleService:
    def __init__(self, store: EventStore):
        self.store = store
        self._roles: dict[str, dict] = {}
        self._cursor = 0
        self._project_new()

    def list_for(self, owner: str) -> list[dict]:
        self._project_new()
        return [self._public(role) for role in self._roles.values()
                if role["owner"] == owner and not role.get("deleted")]

    def get(self, role_id: str) -> dict | None:
        self._project_new()
        role = self._roles.get(role_id)
        return self._public(role) if role and not role.get("deleted") else None

    def get_for(self, owner: str, role_id: str) -> dict | None:
        self._project_new()
        role = self._roles.get(role_id)
        return self._public(role) if role and role["owner"] == owner and not role.get("deleted") else None

    def create(self, owner: str, name: str, *, persona: str = "", duty: str = "",
               capabilities: list[str] | None = None, skills: list[dict] | None = None) -> dict:
        normalized = self._normalize(owner, name, persona, duty, capabilities or [], skills or [])
        if any(r["owner"] == owner and r["name"].casefold() == normalized["name"].casefold()
               and not r.get("deleted") for r in self._roles.values()):
            raise ValueError("role name already exists")
        role = {"role_id": uuid.uuid4().hex, **normalized, "deleted": False}
        self.store.append("agent_role.created", role,
                          idempotency_key=f"agent-role-{role['role_id']}")
        self._project_new()
        return self._public(self._roles[role["role_id"]])

    def update(self, owner: str, role_id: str, patch: dict) -> dict | None:
        current = self.get_for(owner, role_id)
        if current is None:
            return None
        values = {key: (patch[key] if key in patch and patch[key] is not None else current[key]) for key in
                  ("name", "persona", "duty", "capabilities", "skills")}
        normalized = self._normalize(owner, values["name"], values["persona"], values["duty"],
                                     values["capabilities"], values["skills"])
        if any(r["role_id"] != role_id and r["owner"] == owner
               and r["name"].casefold() == normalized["name"].casefold()
               and not r.get("deleted") for r in self._roles.values()):
            raise ValueError("role name already exists")
        self.store.append("agent_role.updated", {"role_id": role_id, **normalized},
                          idempotency_key=f"agent-role-update-{role_id}-{uuid.uuid4().hex}")
        self._project_new()
        return self.get_for(owner, role_id)

    def delete(self, owner: str, role_id: str) -> bool:
        if self.get_for(owner, role_id) is None:
            return False
        self.store.append("agent_role.deleted", {"role_id": role_id},
                          idempotency_key=f"agent-role-delete-{role_id}-{uuid.uuid4().hex}")
        self._project_new()
        return True

    @staticmethod
    def _public(role: dict) -> dict:
        return {key: value for key, value in role.items() if key not in ("owner", "deleted")}

    @staticmethod
    def _normalize(owner: str, name: str, persona: str, duty: str,
                   capabilities: list[str], skills: list[dict]) -> dict:
        owner = owner.strip()
        name = name.strip()
        if not owner or not name or len(name) > 80:
            raise ValueError("owner and a role name up to 80 characters are required")
        if len(persona) > 2000 or len(duty) > 2000:
            raise ValueError("persona and duty are limited to 2000 characters")
        if len(capabilities) > 20:
            raise ValueError("too many capabilities")
        normalized_caps = list(dict.fromkeys(str(value).strip()[:48] for value in capabilities
                                               if str(value).strip()))
        if len(skills) > 20:
            raise ValueError("too many skills")
        normalized_skills = []
        for item in skills:
            if not isinstance(item, dict):
                raise ValueError("skill must be an object")
            skill_name = str(item.get("name", "")).strip()
            instructions = str(item.get("instructions", "")).strip()
            if not skill_name or len(skill_name) > 64 or len(instructions) > 2000:
                raise ValueError("skill names are required and instructions are limited to 2000 characters")
            normalized_skills.append({
                "skill_id": str(item.get("skill_id") or uuid.uuid4().hex)[:80],
                "name": skill_name,
                "instructions": instructions,
                "enabled": item.get("enabled") is not False,
            })
        if len({skill["name"].casefold() for skill in normalized_skills}) != len(normalized_skills):
            raise ValueError("skill names must be unique within a role")
        return {"owner": owner, "name": name, "persona": persona.strip(), "duty": duty.strip(),
                "capabilities": normalized_caps, "skills": normalized_skills}

    def _project_new(self) -> None:
        events = self.store.since(self._cursor)
        for event in events:
            payload = event["payload"]
            if event["kind"] == "agent_role.created":
                self._roles[payload["role_id"]] = payload
            elif event["kind"] == "agent_role.updated" and payload["role_id"] in self._roles:
                self._roles[payload["role_id"]].update(
                    {key: value for key, value in payload.items() if key != "role_id"})
            elif event["kind"] == "agent_role.deleted" and payload["role_id"] in self._roles:
                self._roles[payload["role_id"]]["deleted"] = True
        if events:
            self._cursor = events[-1]["seq"]
