"""Агенты: каждый агент — вызовы Claude API с инструкцией из agents/{name}.md.

Версия агента — хеш текста инструкции (Q26): любая правка человека даёт новую версию.
Во втором раунде спора к инструкции добавляются правила из agents/debate.md (Q34).
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import date

from .config import AGENTS, MODEL, PROMPTS_DIR


@dataclass(frozen=True)
class Agent:
    name: str
    prompt: str
    version: str


def load_agent(name: str) -> Agent:
    """Инструкция агента + общие правила (agents/common.md). Версия считается по обоим текстам,
    поэтому правка общих правил тоже даёт новую версию."""
    prompt = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    common = PROMPTS_DIR / "common.md"
    if common.exists():
        prompt += "\n\n" + common.read_text(encoding="utf-8")
    version = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
    return Agent(name=name, prompt=prompt, version=version)


def parse_json_reply(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("в ответе нет JSON-объекта")
    return json.loads(text[start:end + 1])


def _call_model(client, system: str, content: dict, feedback: list | None = None) -> str:
    body = json.dumps(content, ensure_ascii=False)
    if feedback:
        body += "\n\nЗамечания ОТК к предыдущей попытке (исправь их):\n" + json.dumps(
            feedback, ensure_ascii=False)
    resp = client.messages.create(
        model=MODEL,
        max_tokens=1500,
        system=system,
        messages=[{"role": "user", "content": body}],
    )
    return "".join(getattr(block, "text", "") for block in resp.content)


def run_agent_once(agent: Agent, ticker: str, as_of: date, horizon: int, facts: dict,
                   own_history: dict, client, dry_run: bool,
                   feedback: list | None = None, debate: dict | None = None,
                   reference: dict | None = None) -> dict:
    """Один вызов агента. Возвращает разобранный ответ (ещё без проверки ОТК).

    debate=None — первый раунд. Иначе — второй раунд спора: передаём позиции других агентов.
    """
    if dry_run:
        return {"status": "dry_run", "score": 0.0, "low": None, "high": None,
                "reasoning": "dry-run: модель не вызывалась", "past_effect": "", "cited": []}
    if client is None:
        raise RuntimeError("Нет клиента Anthropic: задайте ANTHROPIC_API_KEY или используйте --dry-run")

    payload = {
        "ticker": ticker,
        "as_of": as_of.isoformat(),
        "target_horizon_days": horizon,
        "agent": agent.name,
        "role": AGENTS[agent.name],
        "reference": reference or {},
        "facts": facts,
        "own_history": own_history,
    }
    system = agent.prompt
    if debate is not None:
        payload["debate"] = debate
        system += "\n\n" + (PROMPTS_DIR / "debate.md").read_text(encoding="utf-8")
    text = _call_model(client, system, payload, feedback)
    try:
        parsed = parse_json_reply(text)
        parsed["status"] = "ok"
    except (ValueError, json.JSONDecodeError):
        parsed = {"status": "invalid", "score": None, "low": None, "high": None,
                  "reasoning": text[:500], "past_effect": "", "cited": []}
    return parsed


def logic_check(agent: Agent, output: dict, facts: dict, client) -> list[str]:
    """Агент ОТК проверяет логику выводов (Q22). Возвращает список замечаний."""
    qc_prompt = (PROMPTS_DIR / "qc_logic.md").read_text(encoding="utf-8")
    payload = {"agent": agent.name, "output": output, "facts": facts}
    text = _call_model(client, qc_prompt, payload)
    try:
        verdict = parse_json_reply(text)
    except (ValueError, json.JSONDecodeError):
        return ["ОТК: ответ проверяющего агента не разобран"]
    if verdict.get("ok", False):
        return []
    return [str(issue) for issue in verdict.get("issues", [])] or ["ОТК: логика не подтверждена"]
