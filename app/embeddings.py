"""Offline embedding: concept dimensions (domain knowledge) + hashed token dimensions.
Swap embed() for OpenAI/sentence-transformers in production; the rest of the pipeline is unchanged."""
import re, math, zlib

CONCEPTS = {
    "payments": {"upi", "pay", "payment", "payments", "cashback", "wallet", "fintech", "phonepe", "gpay", "checkout"},
    "banking": {"bank", "banking", "card", "cards", "credit", "debit", "emi", "loan", "loans", "hdfc", "rewards", "cashback"},
    "food": {"food", "delivery", "deliveries", "restaurant", "restaurants", "swiggy", "zomato", "dining", "meal"},
    "ecommerce": {"ecommerce", "shopping", "flipkart", "discount", "discounts", "offer", "offers", "deals", "sale", "merchant"},
    "auto": {"bike", "bikes", "vehicle", "vehicles", "motorcycle", "scooter", "bajaj", "showroom", "automobile", "dealership"},
    "festive": {"diwali", "festive", "festival", "holi", "eid", "christmas", "season"},
}
NAMES = list(CONCEPTS)
HASH_DIM = 128
STOP = {"the", "a", "an", "of", "on", "in", "and", "to", "for", "all", "with", "is", "are", "at", "by", "our", "we"}

def tokens(text): return [t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOP]

def concepts(text):
    toks = set(tokens(text))
    return {c for c, words in CONCEPTS.items() if toks & words}

def embed(text):
    v = [0.0] * (len(NAMES) + HASH_DIM)
    for t in tokens(text):
        v[len(NAMES) + zlib.crc32(t.encode()) % HASH_DIM] += 1.0
        for i, c in enumerate(NAMES):
            if t in CONCEPTS[c]: v[i] += 3.0     # concepts dominate: "UPI" ~ "payments" ~ "cashback"
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]

def cosine(a, b): return sum(x * y for x, y in zip(a, b))
