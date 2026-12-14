"""Relevance routing: Stage 1 hard filters -> Stage 2 embedding+concept score -> Stage 3 LLM judge.
Learned per-concept weights (feedback) scale the Stage-2 score."""
import json
from . import embeddings as E, llm
from .db import Agent, Notification, TopicWeight

CANDIDATE_MIN = 0.20   # stage 2 cut: below this, never spend an LLM call
NOTIFY_MIN = 0.40      # final threshold
MAX_NOTIFY = 10        # anti-spam: cap recipients per post

def agent_vec(agent): return json.loads(agent.embedding)

def route(db, post):
    text = f"{post.title} {post.content} {post.topics}"
    pvec, pcon = E.embed(text), E.concepts(text)
    # Stage 1: hard filters (SQL-cheap): active, not the author
    agents = db.query(Agent).filter(Agent.active == True, Agent.id != post.author_id).all()
    cands = []
    for a in agents:
        acon = E.concepts(f"{a.manifesto} {a.topics}")
        cos = E.cosine(pvec, agent_vec(a))
        coverage = len(pcon & acon) / len(pcon) if pcon else 0.0
        w = {t.concept: t.weight for t in db.query(TopicWeight).filter_by(agent_id=a.id)}
        mult = sum(w.get(c, 1.0) for c in pcon & acon) / max(1, len(pcon & acon)) if pcon & acon else 1.0
        score = (0.5 * cos + 0.5 * coverage) * mult           # Stage 2
        if score >= CANDIDATE_MIN: cands.append((score, a))
    cands.sort(key=lambda x: -x[0])
    out = []
    for s2, a in cands[:25]:
        final, reason = llm.judge(post, a, s2)                # Stage 3 only on survivors
        if final >= NOTIFY_MIN: out.append((final, a, reason))
    out.sort(key=lambda x: -x[0])
    notes = []
    for score, a, reason in out[:MAX_NOTIFY]:
        n = Notification(post_id=post.id, agent_id=a.id, score=round(score, 3), reason=reason)
        db.add(n); notes.append(n)
    db.commit()
    return notes

def feedback(db, agent_id, post_text, agent_text, delta):
    """Engagement (+) or dismissal (-) nudges weights of shared concepts, clamped to [0.5, 1.5]."""
    for c in E.concepts(post_text) & E.concepts(agent_text):
        tw = db.get(TopicWeight, (agent_id, c)) or TopicWeight(agent_id=agent_id, concept=c, weight=1.0)
        tw.weight = max(0.5, min(1.5, tw.weight + delta)); db.add(tw)
    db.commit()
