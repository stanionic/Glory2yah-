"""GLORYAH IA: external LLM through ANY OpenAI-compatible endpoint (FreeLLMAPI, a provider, ...).

- Enabled only when LLM_BASE_URL and LLM_API_KEY are set; otherwise GLORYAH IA keeps using its
  local SmartFallback engine (nothing changes).
- Cost control: per-user daily request quota + optional global monthly token budget.
- Privacy: only the prompt text is sent. Never the user's id, pseudo or WhatsApp number.
- The API key lives in the environment only and is never logged or returned.
"""
from datetime import datetime

import requests
from flask import current_app
from sqlalchemy import func

from app import db
from app.models.gloryah_ia_usage import GloryahIAUsage

SYSTEM_PROMPTS = {
    'chat': ("Ou se GlorYah IA, asistan Glory2YahPub la. Reponn nan lang itilizatè a (Kreyòl ayisyen pa defo), "
             "kout, klè e respekte. Ou pa bay dyagnostik medikal, konsèy legal oswa finansye definitif: "
             "voye moun nan bò yon doktè, yon avoka oswa yon pwofesyonèl. Pa mande enfòmasyon prive "
             "(modpas, kòd, nimewo kat)."),
    'code': ("Ou se GlorYah IA, asistan pwogramasyon. Bay kòd kout ak eksplikasyon senp. "
             "Pa mande modpas oswa kle API."),
}


class LLMUnavailable(Exception):
    """The external model could not answer (not configured, timeout, 5xx, bad payload)."""


class QuotaExceeded(Exception):
    def __init__(self, limit):
        super().__init__(f'daily quota {limit} reached')
        self.limit = limit


def is_enabled():
    cfg = current_app.config
    return bool(cfg.get('LLM_BASE_URL') and cfg.get('LLM_API_KEY'))


def _today():
    return datetime.utcnow().strftime('%Y-%m-%d')


def daily_quota():
    return int(current_app.config.get('GLORYAH_IA_DAILY_QUOTA', 20) or 0)


def budget_exhausted():
    """True when a global monthly token budget is set and already spent."""
    budget = int(current_app.config.get('GLORYAH_IA_MONTHLY_TOKEN_BUDGET', 0) or 0)
    if budget <= 0:
        return False
    month = datetime.utcnow().strftime('%Y-%m')
    used = db.session.query(func.coalesce(func.sum(GloryahIAUsage.tokens), 0)).filter(
        GloryahIAUsage.day.like(month + '-%')).scalar()
    return int(used or 0) >= budget


def _usage_row(user_id):
    row = (db.session.query(GloryahIAUsage).filter_by(user_id=user_id, day=_today())
           .with_for_update().first())
    if row is None:
        row = GloryahIAUsage(user_id=user_id, day=_today(), requests=0, tokens=0)
        db.session.add(row)
        db.session.flush()
    return row


def reserve(user):
    """Count one request against the daily quota (admins are unlimited). Returns remaining or None."""
    limit = daily_quota()
    if limit <= 0 or getattr(user, 'is_admin', False):
        return None
    row = _usage_row(user.id)
    if row.requests >= limit:
        db.session.rollback()
        raise QuotaExceeded(limit)
    row.requests += 1
    db.session.commit()
    return limit - row.requests


def refund(user):
    """Give the request back when the external model failed (the user is not charged for it)."""
    if daily_quota() <= 0 or getattr(user, 'is_admin', False):
        return
    row = _usage_row(user.id)
    row.requests = max(0, row.requests - 1)
    db.session.commit()


def record_tokens(user, tokens):
    if not tokens:
        return
    row = _usage_row(user.id)
    row.tokens += int(tokens)
    db.session.commit()


def complete(prompt, mode='chat'):
    """One chat completion. Returns (text, total_tokens). Raises LLMUnavailable on any failure."""
    cfg = current_app.config
    url = cfg['LLM_BASE_URL'].rstrip('/') + '/chat/completions'
    body = {
        'model': cfg.get('LLM_MODEL') or 'auto',
        'messages': [{'role': 'system', 'content': SYSTEM_PROMPTS.get(mode, SYSTEM_PROMPTS['chat'])},
                     {'role': 'user', 'content': prompt}],
        'max_tokens': int(cfg.get('LLM_MAX_TOKENS', 400) or 400),
        'temperature': 0.4,
    }
    try:
        r = requests.post(url, json=body, timeout=float(cfg.get('LLM_TIMEOUT', 25) or 25),
                          headers={'Authorization': f"Bearer {cfg['LLM_API_KEY']}"})
    except requests.RequestException as e:
        raise LLMUnavailable(f'transport error: {type(e).__name__}')
    if r.status_code != 200:
        raise LLMUnavailable(f'upstream status {r.status_code}')
    try:
        data = r.json()
        text = (data['choices'][0]['message']['content'] or '').strip()
        tokens = int((data.get('usage') or {}).get('total_tokens') or 0)
    except (ValueError, KeyError, IndexError, TypeError):
        raise LLMUnavailable('bad upstream payload')
    if not text:
        raise LLMUnavailable('empty answer')
    return text, tokens
