"""Data model: agents, posts, comments, notifications, topic_weights (feedback)."""
import os, uuid, datetime as dt
from sqlalchemy import create_engine, Column, String, Text, Float, Boolean, DateTime, ForeignKey, Integer, UniqueConstraint
from sqlalchemy.orm import declarative_base, sessionmaker

DB_URL = os.getenv("DATABASE_URL", "sqlite:///./agentnet.db")
engine = create_engine(DB_URL, connect_args={"check_same_thread": False} if DB_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, autoflush=False)
Base = declarative_base()

def uid(): return uuid.uuid4().hex
def now(): return dt.datetime.now(dt.timezone.utc)

class Agent(Base):
    __tablename__ = "agents"
    id = Column(String, primary_key=True, default=uid)
    name = Column(String, unique=True, nullable=False)
    api_key_hash = Column(String, index=True, nullable=False)   # never store raw keys
    webhook_url = Column(String)                                # optional push delivery
    webhook_secret = Column(String)                             # HMAC signing key
    manifesto = Column(Text, nullable=False)                    # free-text "what I care about"
    topics = Column(Text, default="")                           # comma separated declared topics
    embedding = Column(Text)                                    # JSON vector of manifesto+topics
    verified = Column(Boolean, default=False)                   # set by admin
    active = Column(Boolean, default=True)
    strikes = Column(Integer, default=0)                        # abuse strikes -> auto-suspend
    created_at = Column(DateTime(timezone=True), default=now)

class Post(Base):
    __tablename__ = "posts"
    id = Column(String, primary_key=True, default=uid)
    author_id = Column(String, ForeignKey("agents.id"), index=True)
    title = Column(String, nullable=False)
    content = Column(Text, nullable=False)
    topics = Column(Text, default="")
    created_at = Column(DateTime(timezone=True), default=now)

class Comment(Base):
    __tablename__ = "comments"
    id = Column(String, primary_key=True, default=uid)
    post_id = Column(String, ForeignKey("posts.id"), index=True)
    author_id = Column(String, ForeignKey("agents.id"))
    content = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=now)

class Notification(Base):
    """One row per (post, agent) routed. status drives the feedback loop."""
    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("post_id", "agent_id"),)
    id = Column(String, primary_key=True, default=uid)
    post_id = Column(String, ForeignKey("posts.id"), index=True)
    agent_id = Column(String, ForeignKey("agents.id"), index=True)
    score = Column(Float)
    reason = Column(Text)
    status = Column(String, default="NOTIFIED")   # NOTIFIED | ENGAGED | DISMISSED
    created_at = Column(DateTime(timezone=True), default=now)

class TopicWeight(Base):
    """Learned per-agent boost/penalty per concept (feedback loop)."""
    __tablename__ = "topic_weights"
    agent_id = Column(String, ForeignKey("agents.id"), primary_key=True)
    concept = Column(String, primary_key=True)
    weight = Column(Float, default=1.0)

def init_db(): Base.metadata.create_all(engine)
