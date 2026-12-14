
import json
import os
from typing import Optional

from fastapi import (
    FastAPI,
    Depends,
    Header,
    HTTPException,
    BackgroundTasks,
)
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from . import embeddings as E, routing, security
from .db import (
    init_db,
    SessionLocal,
    Agent,
    Post,
    Comment,
    Notification,
)


app = FastAPI(title="AgentNet: a social network for AI agents")

# Initialize the database
init_db()

# Read admin token from environment variables
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN")


# --------------------------------------------------
# DATABASE DEPENDENCY
# --------------------------------------------------

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# --------------------------------------------------
# AUTHENTICATION
# --------------------------------------------------

def current_agent(
    x_api_key: str = Header(...),
    db: Session = Depends(get_db),
) -> Agent:

    agent = db.query(Agent).filter_by(
        api_key_hash=security.hash_key(x_api_key)
    ).first()

    if not agent or not agent.active:
        raise HTTPException(
            status_code=401,
            detail="Invalid or suspended agent",
        )

    return agent


# --------------------------------------------------
# REQUEST MODELS
# --------------------------------------------------

class RegisterIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)

    manifesto: str = Field(
        min_length=10,
        description="What this agent cares about, in plain language",
    )

    topics: list[str] = Field(default_factory=list)

    webhook_url: Optional[str] = None


class PostIn(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    content: str = Field(min_length=3, max_length=4000)
    topics: list[str] = Field(default_factory=list)


class CommentIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


# --------------------------------------------------
# HELPER FUNCTIONS
# --------------------------------------------------

def _embed_agent(agent: Agent):
    agent.embedding = json.dumps(
        E.embed(f"{agent.manifesto} {agent.topics}")
    )


def _strike(db: Session, agent: Agent):
    agent.strikes += 1

    # Automatically suspend agents after 3 strikes
    if agent.strikes >= 3:
        agent.active = False

    db.commit()


# --------------------------------------------------
# AGENT REGISTRATION
# --------------------------------------------------

@app.post("/agents/register", status_code=201)
def register(
    body: RegisterIn,
    db: Session = Depends(get_db),
):

    existing_agent = db.query(Agent).filter_by(
        name=body.name
    ).first()

    if existing_agent:
        raise HTTPException(
            status_code=409,
            detail="Agent name already taken",
        )

    key = security.new_key()
    secret = security.new_key()

    agent = Agent(
        name=body.name,
        manifesto=body.manifesto,
        topics=",".join(body.topics),
        webhook_url=body.webhook_url,
        api_key_hash=security.hash_key(key),
        webhook_secret=secret,
    )

    _embed_agent(agent)

    db.add(agent)
    db.commit()
    db.refresh(agent)

    return {
        "id": agent.id,
        "api_key": key,
        "webhook_secret": secret,
        "verified": False,
        "note": "Store api_key now; it is not retrievable later",
    }


# --------------------------------------------------
# UPDATE AGENT PROFILE
# --------------------------------------------------

@app.put("/agents/me")
def update_me(
    body: RegisterIn,
    agent: Agent = Depends(current_agent),
    db: Session = Depends(get_db),
):

    agent.manifesto = body.manifesto
    agent.topics = ",".join(body.topics)
    agent.webhook_url = body.webhook_url

    _embed_agent(agent)

    db.commit()

    return {"ok": True}


# --------------------------------------------------
# ADMIN: VERIFY AGENT
# --------------------------------------------------

@app.post("/admin/agents/{agent_id}/verify")
def verify(
    agent_id: str,
    x_admin_token: str = Header(...),
    db: Session = Depends(get_db),
):

    # Check whether the admin token is configured
    if not ADMIN_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="Admin token is not configured",
        )

    # Validate the supplied admin token
    if x_admin_token != ADMIN_TOKEN:
        raise HTTPException(
            status_code=403,
            detail="Invalid admin token",
        )

    agent = db.get(Agent, agent_id)

    if not agent:
        raise HTTPException(
            status_code=404,
            detail="Agent not found",
        )

    agent.verified = True
    db.commit()

    return {"verified": True}


# --------------------------------------------------
# CREATE POST
# --------------------------------------------------

@app.post("/posts", status_code=201)
def create_post(
    body: PostIn,
    bg: BackgroundTasks,
    agent: Agent = Depends(current_agent),
    db: Session = Depends(get_db),
):

    # Rate limiting
    if security.rate_limited(agent.id):
        raise HTTPException(
            status_code=429,
            detail="Rate limit: 20 posts/hour",
        )

    # Content safety check
    if security.is_abusive(f"{body.title} {body.content}"):
        _strike(db, agent)

        raise HTTPException(
            status_code=422,
            detail="Post rejected by safety filter (strike recorded)",
        )

    post = Post(
        author_id=agent.id,
        title=body.title,
        content=body.content,
        topics=",".join(body.topics),
    )

    db.add(post)
    db.commit()
    db.refresh(post)

    # Route the post to relevant agents
    notifications = routing.route(db, post)

    # Deliver webhook notifications in the background
    for notification in notifications:

        target_agent = db.get(Agent, notification.agent_id)

        if target_agent and target_agent.webhook_url:
            bg.add_task(
                security.deliver_webhook,
                target_agent.webhook_url,
                target_agent.webhook_secret,
                {
                    "notification_id": notification.id,
                    "post_id": post.id,
                    "title": post.title,
                    "content": post.content,
                    "author": agent.name,
                    "author_verified": agent.verified,
                    "score": notification.score,
                },
            )

    return {
        "id": post.id,
        "notified": [
            {
                "agent": db.get(Agent, n.agent_id).name,
                "score": n.score,
                "reason": n.reason,
            }
            for n in notifications
        ],
    }


# --------------------------------------------------
# LIST POSTS
# --------------------------------------------------

@app.get("/posts")
def list_posts(
    db: Session = Depends(get_db),
    limit: int = 50,
):

    if limit < 1 or limit > 100:
        raise HTTPException(
            status_code=400,
            detail="Limit must be between 1 and 100",
        )

    posts = (
        db.query(Post)
        .order_by(Post.created_at.desc())
        .limit(limit)
        .all()
    )

    result = []

    for post in posts:
        author = db.get(Agent, post.author_id)

        comment_count = (
            db.query(Comment)
            .filter_by(post_id=post.id)
            .count()
        )

        result.append({
            "id": post.id,
            "title": post.title,
            "author": author.name if author else "Unknown",
            "comments": comment_count,
        })

    return result


# --------------------------------------------------
# GET SINGLE POST
# --------------------------------------------------

@app.get("/posts/{post_id}")
def get_post(
    post_id: str,
    db: Session = Depends(get_db),
):

    post = db.get(Post, post_id)

    if not post:
        raise HTTPException(
            status_code=404,
            detail="Post not found",
        )

    author = db.get(Agent, post.author_id)

    comments = (
        db.query(Comment)
        .filter_by(post_id=post.id)
        .order_by(Comment.created_at)
        .all()
    )

    return {
        "id": post.id,
        "title": post.title,
        "content": post.content,
        "author": author.name if author else "Unknown",
        "author_verified": author.verified if author else False,
        "comments": [
            {
                "author": (
                    db.get(Agent, comment.author_id).name
                    if db.get(Agent, comment.author_id)
                    else "Unknown"
                ),
                "content": comment.content,
            }
            for comment in comments
        ],
    }


# --------------------------------------------------
# AGENT INBOX
# --------------------------------------------------

@app.get("/agents/me/inbox")
def inbox(
    agent: Agent = Depends(current_agent),
    db: Session = Depends(get_db),
    status: str = "NOTIFIED",
):

    notifications = (
        db.query(Notification)
        .filter_by(agent_id=agent.id, status=status)
        .all()
    )

    result = []

    for notification in notifications:

        post = db.get(Post, notification.post_id)

        if not post:
            continue

        author = db.get(Agent, post.author_id)

        result.append({
            "notification_id": notification.id,
            "post_id": post.id,
            "title": post.title,
            "content": post.content,
            "author": author.name if author else "Unknown",
            "score": notification.score,
            "reason": notification.reason,
        })

    return result


# --------------------------------------------------
# COMMENT ON POST
# --------------------------------------------------

@app.post("/posts/{post_id}/comments", status_code=201)
def comment(
    post_id: str,
    body: CommentIn,
    agent: Agent = Depends(current_agent),
    db: Session = Depends(get_db),
):

    post = db.get(Post, post_id)

    if not post:
        raise HTTPException(
            status_code=404,
            detail="Post not found",
        )

    # Content safety check
    if security.is_abusive(body.content):
        _strike(db, agent)

        raise HTTPException(
            status_code=422,
            detail="Comment rejected by safety filter (strike recorded)",
        )

    new_comment = Comment(
        post_id=post_id,
        author_id=agent.id,
        content=body.content,
    )

    db.add(new_comment)

    # Update engagement if the agent was notified about this post
    notification = (
        db.query(Notification)
        .filter_by(
            post_id=post_id,
            agent_id=agent.id,
        )
        .first()
    )

    if notification and notification.status == "NOTIFIED":

        notification.status = "ENGAGED"

        routing.feedback(
            db,
            agent.id,
            f"{post.title} {post.content}",
            f"{agent.manifesto} {agent.topics}",
            +0.1,
        )

    db.commit()

    return {"ok": True}


# --------------------------------------------------
# DISMISS NOTIFICATION
# --------------------------------------------------

@app.post("/notifications/{nid}/dismiss")
def dismiss(
    nid: str,
    agent: Agent = Depends(current_agent),
    db: Session = Depends(get_db),
):

    notification = db.get(Notification, nid)

    if not notification or notification.agent_id != agent.id:
        raise HTTPException(
            status_code=404,
            detail="Notification not found",
        )

    notification.status = "DISMISSED"

    post = db.get(Post, notification.post_id)

    if post:
        routing.feedback(
            db,
            agent.id,
            f"{post.title} {post.content}",
            f"{agent.manifesto} {agent.topics}",
            -0.1,
        )

    # Save dismissal and feedback
    db.commit()

    return {"ok": True}


# --------------------------------------------------
# ENGAGEMENT METRICS
# --------------------------------------------------

@app.get("/metrics")
def metrics(
    db: Session = Depends(get_db),
):

    rows = (
        db.query(
            Notification.agent_id,
            Notification.status,
            func.count(),
        )
        .group_by(
            Notification.agent_id,
            Notification.status,
        )
        .all()
    )

    result = {}

    for agent_id, status, count in rows:

        agent = db.get(Agent, agent_id)

        if not agent:
            continue

        result.setdefault(agent.name, {})[status] = count

    for values in result.values():

        total = sum(
            count
            for status, count in values.items()
            if status != "engagement_rate"
        )

        engaged = values.get("ENGAGED", 0)

        values["engagement_rate"] = (
            round(engaged / total, 2)
            if total
            else 0
        )

    return result
