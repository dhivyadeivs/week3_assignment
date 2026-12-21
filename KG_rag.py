import os
import json
import requests
import streamlit as st
from bs4 import BeautifulSoup
from urllib.parse import urljoin
from openai import OpenAI
from neo4j import GraphDatabase
from dotenv import load_dotenv

load_dotenv(override=True)
ai = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

BASE_URL = "https://www.tn.gov.in/scheme_list.php?dep_id=Mg=="
RAW_CACHE_FILE = "tn_schemes_raw.json"
GRAPH_CACHE_FILE = "tn_schemes_graph.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
STOPWORDS = {"scheme", "schemes", "tamil", "nadu", "government", "govt", "details", "what", "for", "the", "and"}


# ─────────────────────────────────────────────
# HELPERS: Clean LLM JSON & Read/Write Cache
# ─────────────────────────────────────────────
def ask_llm(prompt, temperature=0):
    res = ai.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
        temperature=temperature,
    )
    return res.choices[0].message.content.strip()


def parse_json_reply(text, fallback):
    if "```" in text:
        text = text.split("```")[1].removeprefix("json").strip()
    try:
        return json.loads(text)
    except Exception:
        return fallback


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ─────────────────────────────────────────────
# STEP 1: Scrape Schemes + Detail Pages (Cached)
# ─────────────────────────────────────────────
def scrape_detail_page(url):
    try:
        res = requests.get(url, headers=HEADERS, timeout=15)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")
        rows = []
        for tr in soup.select("table tr"):
            cols = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if len(cols) >= 2:
                rows.append(f"{cols[0]}: {' '.join(cols[1:])}")
        return " ; ".join(rows)[:1500]
    except Exception:
        return ""


def get_schemes(force_refresh=False):
    if not force_refresh and os.path.exists(RAW_CACHE_FILE):
        return load_json(RAW_CACHE_FILE)

    res = requests.get(BASE_URL, headers=HEADERS, timeout=20)
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")

    chunks = []
    for row in soup.select("table tr"):
        cols = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if len(cols) < 2 or "Scheme" in cols[0]:
            continue

        text = " | ".join(cols)
        link = row.find("a", href=True)
        if link and "scheme" in link["href"].lower():
            details = scrape_detail_page(urljoin(BASE_URL, link["href"]))
            if details:
                text += f"\nDetails: {details}"
        chunks.append(text)

    # Fallback if the site has no standard table rows
    if not chunks:
        body = soup.select_one("#content, .content, main, body")
        for block in body.find_all(["li", "div", "p"]):
            t = block.get_text(" ", strip=True)
            if len(t) > 60 and "scheme" in t.lower():
                chunks.append(t)

    chunks = list(dict.fromkeys(chunks))  # Remove duplicates
    save_json(RAW_CACHE_FILE, chunks)
    return chunks


# ─────────────────────────────────────────────
# STEP 2: Extract Entities & Relations (Cached)
# ─────────────────────────────────────────────
def get_graph_data(chunks, force_refresh=False):
    if not force_refresh and os.path.exists(GRAPH_CACHE_FILE):
        data = load_json(GRAPH_CACHE_FILE)
        return data["entities"], data["relations"]

    entities, relations = [], []
    seen_e, seen_r = set(), set()

    for chunk in chunks:
        prompt = f"""Extract Tamil Nadu government scheme entities and relations.
Entity types: SCHEME, DEPARTMENT, BENEFICIARY, BENEFIT, ELIGIBILITY, DOCUMENT, SUBSIDY.
Relation types: ADMINISTERED_BY, TARGETS, PROVIDES, REQUIRES, HAS_SUBSIDY.

Return ONLY valid JSON:
{{
  "entities": [{{"name": "Scheme Name", "type": "SCHEME"}}],
  "relations": [{{"source": "Scheme Name", "relation": "TARGETS", "target": "Farmers"}}]
}}

Text: {chunk}"""

        data = parse_json_reply(ask_llm(prompt), {"entities": [], "relations": []})

        for e in data.get("entities", []):
            name = e.get("name")
            if name and name not in seen_e:
                seen_e.add(name)
                entities.append(e)

        for r in data.get("relations", []):
            key = (r.get("source"), r.get("relation"), r.get("target"))
            if all(key) and key not in seen_r:
                seen_r.add(key)
                relations.append(r)

    save_json(GRAPH_CACHE_FILE, {"entities": entities, "relations": relations})
    return entities, relations


# ─────────────────────────────────────────────
# STEP 3: Neo4j Connection & Upload Helper
# ─────────────────────────────────────────────
def upload_to_neo4j(driver, database, entities, relations, clear_first=False):
    with driver.session(database=database) as s:
        if clear_first:
            s.run("MATCH (n) DETACH DELETE n")
        s.run("CREATE CONSTRAINT entity_name_unique IF NOT EXISTS FOR (n:Entity) REQUIRE n.name IS UNIQUE")
        s.run("""
            UNWIND $entities AS e
            MERGE (n:Entity {name: e.name})
            SET n.type = e.type
        """, entities=entities)
        s.run("""
            UNWIND $relations AS r
            MATCH (a:Entity {name: r.source}), (b:Entity {name: r.target})
            MERGE (a)-[:RELATES {type: r.relation}]->(b)
        """, relations=relations)


@st.cache_resource
def init_neo4j():
    env = lambda k, default="": (os.getenv(k) or default).strip().strip("'\"")
    uri = env("NEO4J_URI").replace("neo4j+s://", "neo4j+ssc://").replace("bolt+s://", "bolt+ssc://")
    db = env("NEO4J_DATABASE", "neo4j")
    user = env("NEO4J_USERNAME") or env("NEO4J_USER") or db
    pwd = env("NEO4J_PASSWORD")

    driver = GraphDatabase.driver(uri, auth=(user, pwd))
    driver.verify_connectivity(database=db)

    # Auto-upload only if the database is empty
    with driver.session(database=db) as s:
        count = s.run("MATCH (n:Entity) RETURN count(n) AS c").single()["c"]
    if count == 0:
        entities, relations = get_graph_data(get_schemes())
        upload_to_neo4j(driver, db, entities, relations)

    return driver, db


# ─────────────────────────────────────────────
# STEP 4: Search Graph & Answer Questions
# ─────────────────────────────────────────────
def extract_search_tokens(question):
    prompt = (
        "Extract 3-6 distinctive search words (scheme names, beneficiaries, benefits, departments) "
        f'from this question as a JSON array: "{question}"'
    )
    keywords = parse_json_reply(ask_llm(prompt), question.split())

    tokens = []
    for kw in keywords:
        for word in kw.replace("'", " ").split():
            w = word.strip(".,?!\"()").lower()
            if len(w) >= 3 and w not in STOPWORDS and w not in tokens:
                tokens.append(w)

    return tokens or [w.lower() for w in question.split() if len(w) >= 3]


def search_graph(driver, database, question):
    tokens = extract_search_tokens(question)

    with driver.session(database=database) as s:
        records = s.run("""
            MATCH (n:Entity)
            WITH n, size([t IN $tokens WHERE toLower(n.name) CONTAINS t]) AS score
            WHERE score > 0
            ORDER BY score DESC
            LIMIT 12
            OPTIONAL MATCH (n)-[r:RELATES]->(m)
            OPTIONAL MATCH (p)-[r2:RELATES]->(n)
            OPTIONAL MATCH (p)-[r3:RELATES]->(sibling)
            WHERE p.type = 'SCHEME'
            RETURN n.name AS entity, n.type AS type,
                   collect(DISTINCT {rel: r.type, target: m.name}) AS out,
                   collect(DISTINCT {rel: r2.type, source: p.name}) AS inc,
                   collect(DISTINCT {scheme: p.name, rel: r3.type, detail: sibling.name}) AS scheme_facts
        """, tokens=tokens)

        blocks = []
        for rec in records:
            d = rec.data()
            lines = [f"{d['entity']} ({d['type']})"]
            lines += [f"  → {d['entity']} --{o['rel']}--> {o['target']}" for o in d["out"] if o["target"]]
            lines += [f"  ← {i['source']} --{i['rel']}--> {d['entity']}" for i in d["inc"] if i["source"]]
            lines += [f"  • {sf['scheme']} --{sf['rel']}--> {sf['detail']}" for sf in d["scheme_facts"] if sf["scheme"] and sf["detail"]]
            blocks.append("\n".join(lines))

    return "\n\n".join(dict.fromkeys(blocks)) if blocks else "No matching scheme info found in the graph."


def ask_bot(driver, database, question, history):
    context = search_graph(driver, database, question)
    messages = [{
        "role": "system",
        "content": (
            "You are a helpful Tamil Nadu Government Schemes assistant. "
            "Answer based ONLY on the provided Knowledge Graph context. "
            "If the context lacks the answer, say you don't have details for that scheme."
        ),
    }]
    messages.extend(history[-4:])
    messages.append({"role": "user", "content": f"Knowledge Graph Context:\n{context}\n\nQuestion: {question}"})

    res = ai.chat.completions.create(model="gpt-4o-mini", messages=messages, temperature=0.2)
    return res.choices[0].message.content, context


# ─────────────────────────────────────────────
# STEP 5: Streamlit Chat UI
# ─────────────────────────────────────────────
st.set_page_config(page_title="TN Govt Schemes Assistant", page_icon="🏛️")
st.title("🏛️ Tamil Nadu Government Schemes Chatbot")
st.caption("Powered by Neo4j Knowledge Graph + OpenAI")

driver, db_name = init_neo4j()

with st.sidebar:
    st.subheader("Controls")
    if st.button("Clear Chat"):
        st.session_state.messages = []
        st.rerun()
    if st.button("Re-sync Graph to Neo4j"):
        with st.spinner("Re-uploading graph to Neo4j..."):
            entities, relations = get_graph_data(get_schemes())
            upload_to_neo4j(driver, db_name, entities, relations, clear_first=True)
        st.success(f"Synced {len(entities)} entities and {len(relations)} relations!")

st.session_state.setdefault("messages", [])

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])

if prompt := st.chat_input("Ask about a Tamil Nadu government scheme..."):
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        with st.spinner("Searching knowledge graph..."):
            reply, context = ask_bot(driver, db_name, prompt, st.session_state.messages[:-1])
        st.markdown(reply)
        with st.expander("View retrieved Knowledge Graph context"):
            st.text(context)

    st.session_state.messages.append({"role": "assistant", "content": reply})
