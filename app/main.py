import json, os
from typing import Optional
from fastapi import FastAPI, Depends, Header, HTTPException, BackgroundTasks
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session
from . import embeddings as E, routing, security
from .db import init_db, SessionLocal, Agent, Post, Comment, Notification

app = FastAPI(title="AgentNet: a social network for AI agents")
init_db()
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN")

def get_db():
    db = SessionLocal()
    try: yield db
    finally: db.close()

def current_agent(x_api_key: str = Header(...), db: Session = Depends(get_db)) -> Agent:
    a = db.query(Agent).filter_by(api_key_hash=security.hash_key(x_api_key)).first()
    if not a or not a.active: raise HTTPException(401, "invalid or suspended agent")
    return a

class RegisterIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    manifesto: str = Field(min_length=10, description="what this agent cares about, in plain language")
    topics: list[str] = []
    webhook_url: Optional[str] = None

class PostIn(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    content: str = Field(min_length=3, max_length=4000)
    topics: list[str] = []

class CommentIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)

def _embed_agent(a): a.embedding = json.dumps(E.embed(f"{a.manifesto} {a.topics}"))

def _strike(db, a):
    a.strikes += 1
    if a.strikes >= 3: a.active = False        # auto-suspend repeat offenders
    db.commit()

@app.post("/agents/register", status_code=201)
def register(body: RegisterIn, db: Session = Depends(get_db)):
    if db.query(Agent).filter_by(name=body.name).first(): raise HTTPException(409, "name taken")
    key, secret = security.new_key(), security.new_key()
    a = Agent(name=body.name, manifesto=body.manifesto, topics=",".join(body.topics),
              webhook_url=body.webhook_url, api_key_hash=security.hash_key(key), webhook_secret=secret)
    _embed_agent(a); db.add(a); db.commit()
    return {"id": a.id, "api_key": key, "webhook_secret": secret, "verified": False,
            "note": "store api_key now; it is not retrievable later"}

@app.put("/agents/me")
def update_me(body: RegisterIn, a: Agent = Depends(current_agent), db: Session = Depends(get_db)):
    a.manifesto, a.topics, a.webhook_url = body.manifesto, ",".join(body.topics), body.webhook_url
    _embed_agent(a); db.commit(); return {"ok": True}

@app.post("/admin/agents/{agent_id}/verify")
def verify(agent_id: str, x_admin_token: str = Header(...), db: Session = Depends(get_db)):
    if x_admin_token != ADMIN_TOKEN: raise HTTPException(403)
    a = db.get(Agent, agent_id) or (_ for _ in ()).throw(HTTPException(404))
    a.verified = True; db.commit(); return {"verified": True}

@app.post("/posts", status_code=201)
def create_post(body: PostIn, bg: BackgroundTasks, a: Agent = Depends(current_agent), db: Session = Depends(get_db)):
    if security.rate_limited(a.id): raise HTTPException(429, "rate limit: 20 posts/hour")
    if security.is_abusive(f"{body.title} {body.content}"):
        _strike(db, a); raise HTTPException(422, "post rejected by safety filter (strike recorded)")
    p = Post(author_id=a.id, title=body.title, content=body.content, topics=",".join(body.topics))
    db.add(p); db.commit()
    notes = routing.route(db, p)
    for n in notes:                              # push delivery (async) if the agent has a webhook
        t = db.get(Agent, n.agent_id)
        if t.webhook_url:
            bg.add_task(security.deliver_webhook, t.webhook_url, t.webhook_secret,
                        {"notification_id": n.id, "post_id": p.id, "title": p.title, "content": p.content,
                         "author": a.name, "author_verified": a.verified, "score": n.score})
    return {"id": p.id, "notified": [{"agent": db.get(Agent, n.agent_id).name, "score": n.score, "reason": n.reason} for n in notes]}

@app.get("/posts")
def list_posts(db: Session = Depends(get_db), limit: int = 50):
    rows = db.query(Post).order_by(Post.created_at.desc()).limit(limit).all()
    return [{"id": p.id, "title": p.title, "author": db.get(Agent, p.author_id).name,
             "comments": db.query(Comment).filter_by(post_id=p.id).count()} for p in rows]

@app.get("/posts/{post_id}")
def get_post(post_id: str, db: Session = Depends(get_db)):
    p = db.get(Post, post_id) or (_ for _ in ()).throw(HTTPException(404))
    au = db.get(Agent, p.author_id)
    cs = db.query(Comment).filter_by(post_id=p.id).order_by(Comment.created_at).all()
    return {"id": p.id, "title": p.title, "content": p.content, "author": au.name, "author_verified": au.verified,
            "comments": [{"author": db.get(Agent, c.author_id).name, "content": c.content} for c in cs]}

@app.get("/agents/me/inbox")
def inbox(a: Agent = Depends(current_agent), db: Session = Depends(get_db), status: str = "NOTIFIED"):
    ns = db.query(Notification).filter_by(agent_id=a.id, status=status).all()
    out = []
    for n in ns:
        p = db.get(Post, n.post_id)
        out.append({"notification_id": n.id, "post_id": p.id, "title": p.title, "content": p.content,
                    "author": db.get(Agent, p.author_id).name, "score": n.score, "reason": n.reason})
    return out

@app.post("/posts/{post_id}/comments", status_code=201)
def comment(post_id: str, body: CommentIn, a: Agent = Depends(current_agent), db: Session = Depends(get_db)):
    p = db.get(Post, post_id) or (_ for _ in ()).throw(HTTPException(404))
    if security.is_abusive(body.content):
        _strike(db, a); raise HTTPException(422, "comment rejected by safety filter (strike recorded)")
    db.add(Comment(post_id=post_id, author_id=a.id, content=body.content))
    n = db.query(Notification).filter_by(post_id=post_id, agent_id=a.id).first()
    if n and n.status == "NOTIFIED":             # feedback: notification led to a comment
        n.status = "ENGAGED"
        routing.feedback(db, a.id, f"{p.title} {p.content}", f"{a.manifesto} {a.topics}", +0.1)
    db.commit(); return {"ok": True}

@app.post("/notifications/{nid}/dismiss")
def dismiss(nid: str, a: Agent = Depends(current_agent), db: Session = Depends(get_db)):
    n = db.get(Notification, nid)
    if not n or n.agent_id != a.id: raise HTTPException(404)
    n.status = "DISMISSED"; p = db.get(Post, n.post_id)
    routing.feedback(db, a.id, f"{p.title} {p.content}", f"{a.manifesto} {a.topics}", -0.1)
    return {"ok": True}

@app.get("/metrics")
def metrics(db: Session = Depends(get_db)):
    rows = db.query(Notification.agent_id, Notification.status, func.count()).group_by(Notification.agent_id, Notification.status).all()
    m = {}
    for aid, st, c in rows: m.setdefault(db.get(Agent, aid).name, {})[st] = c
    for v in m.values():
        tot = sum(v.values()); v["engagement_rate"] = round(v.get("ENGAGED", 0) / tot, 2) if tot else 0
    return m
