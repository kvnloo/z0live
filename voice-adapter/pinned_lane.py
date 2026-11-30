"""Exact-account lane transport. No hosted sessions are registered by default."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import NamedTuple


class Route(NamedTuple):
    provider: str
    model: str
    account: str  # Admission ledger key, not proof of provider identity.


class Usage(NamedTuple):
    input_tokens: int | None
    output_tokens: int | None
    cache_read_input_tokens: int | None
    cache_write_input_tokens: int | None
    input_includes_cache: bool


def count(fields, key):
    value = fields.get(key) if isinstance(fields, Mapping) else None
    return value if type(value) is int and value >= 0 else None


def identity(value):
    return value if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True)
class Final:
    provider: str
    model: str | None
    principal: str | None  # Native account identity proved by this authenticated session.
    usage: Usage
    text: str
    request_id: str | None
    usable_stop: bool


def anthropic_final(message, principal):
    """Completed native Messages record, not the DirectSDK chat wrapper."""
    usage = message.get('usage')
    blocks = message.get('content') or []
    text = ''.join(b['text'] for b in blocks if b.get('type') == 'text')
    return Final('claude-subscription-directsdk-experimental', identity(message.get('model')), identity(principal),
                 Usage(count(usage, 'input_tokens'), count(usage, 'output_tokens'),
                       count(usage, 'cache_read_input_tokens'), count(usage, 'cache_creation_input_tokens'), False),
                 text, identity(message.get('id')), message.get('stop_reason') in ('end_turn', 'stop_sequence'))


def codex_final(event, principal):
    """Native Responses terminal event, before compatibility normalization."""
    response = event['response']
    usage = response.get('usage') or {}
    text = ''.join(part['text'] for item in response.get('output') or []
                   if item.get('type') == 'message' and item.get('role') == 'assistant'
                   for part in item.get('content') or [] if part.get('type') == 'output_text')
    return Final('openai-codex', identity(response.get('model')), identity(principal),
                 Usage(count(usage, 'input_tokens'), count(usage, 'output_tokens'),
                       count(usage.get('input_tokens_details'), 'cached_tokens'), None, True),
                 text, identity(response.get('id')),
                 event.get('type') == 'response.completed' and response.get('status') == 'completed')


@dataclass(frozen=True)
class Session:
    provider: str
    principal: str
    # Must capture the very credential whose identity was verified, without pool rotation,
    # fallback, retries, redirects or ambient login lookup. One call returns one native final.
    complete: Callable[..., Final]


@dataclass(frozen=True)
class Binding:
    principal: str  # Independently enrolled provider identity, never from POST data.
    prepare: Callable[[float], Session]  # Identity-only; may not send inference.


class Refusal(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


def pinned_ask(body, bindings, clock):
    start = clock()
    required = {'provider', 'model', 'account', 'user'}
    if (not isinstance(body, dict) or not required <= body.keys()
            or body.keys() - required - {'system', 'max_tokens', 'timeout'}
            or any(not isinstance(body[k], str) or not body[k].strip() for k in required)
            or not isinstance(body.get('system', ''), str)):
        raise Refusal(400, 'invalid_pinned_request')
    max_tokens, timeout = body.get('max_tokens', 300), body.get('timeout', 3.0)
    if (type(max_tokens) is not int or not 1 <= max_tokens <= 4096
            or type(timeout) not in (float, int) or not 0 < timeout <= 60):
        raise Refusal(400, 'invalid_pinned_request')
    route = Route(body['provider'], body['model'], body['account'])
    if not bindings:
        raise Refusal(503, 'pinned_transport_unavailable')
    binding = bindings.get(route)
    if binding is None:
        raise Refusal(403, 'route_not_pinned')
    session = binding.prepare(timeout)
    if (not identity(binding.principal) or session.provider != route.provider
            or session.principal != binding.principal):
        raise Refusal(403, 'credential_mismatch')
    remaining = timeout - (clock() - start)
    if remaining <= 0:
        raise TimeoutError
    messages = ([{'role': 'system', 'content': body['system']}] if body.get('system') else [])
    messages.append({'role': 'user', 'content': body['user']})
    final = session.complete(model=route.model, messages=messages, max_tokens=max_tokens, timeout=remaining)
    total = clock() - start
    usage = final.usage
    receipt = {'served_provider': final.provider, 'served_model': final.model,
               'served_account': final.principal, 'request_id': final.request_id,
               'usage': usage._asdict()}
    outcome = {'receipt': receipt, 'total_s': round(total, 3)}
    if final.principal and final.model and (final.provider, final.model, final.principal) != (
            route.provider, route.model, binding.principal):
        return 502, dict(outcome, error='provider_fallback')
    if (not final.request_id or not final.principal or not final.model
            or usage.input_tokens is None or usage.output_tokens is None):
        return 502, dict(outcome, error='missing_native_receipt')
    if total > timeout:
        return 504, dict(outcome, error='provider_timeout')
    if not final.usable_stop or not final.text.strip():
        return 502, dict(outcome, error='unusable_reply')
    return 200, dict(outcome, text=final.text)
