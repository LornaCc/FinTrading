"""Prepare trusted session context for the model's next action."""
from dataclasses import dataclass

from ..conversation_memory import resolve_turn
from .prompts import turn_policy


@dataclass
class TurnPlan:
    question: str
    policy: dict
    memory: dict
    public: dict


def prepare_turn(conn, conversation_id, question, user_message_id=None):
    resolved = resolve_turn(conn, conversation_id, question, message_id=user_message_id)
    effective = resolved['question']
    policy = turn_policy(effective)
    current = resolved.get('current_topic') or {}
    if current.get('status') == 'expired':
        current = {}
    market = current.get('market')
    preference = resolved.get('preferences', {}).get('preferred_market') or {}
    if not market and preference.get('status') == 'confirmed':
        market = preference.get('value')
    memory = {**resolved['memory'], 'turn_resolution': {key: resolved[key] for key in
              ('question', 'original_question', 'resolved_followup', 'resolution')}}
    public = {'version': 'session-orchestrator-v2',
              'intent': 'financial_research' if policy['requires_research'] else None,
              'next_action': 'delegate_research' if policy['requires_research'] else 'model_decision',
              'resolved_followup': resolved['resolved_followup'],
              'topic_id': current.get('topic_id'), 'topic': current.get('label'),
              'market': market, 'effective_question': effective,
              'tool_budget': 8, 'research_task_budget': 1}
    return TurnPlan(effective, policy, memory, public)
