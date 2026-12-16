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

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


# ─────────────────────────────────────────────
# STEP 1: Scrape Schemes (with Local JSON Cache)
# ─────────────────────────────────────────────
def scrape_scheme_detail(detail_url):
    try:
        res = requests.get(detail_url, headers=HEADERS, timeout=15)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")
        details = []
        for row in soup.select("table tr"):
            cols = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
            if len(cols) >= 2:
                details.append(f"{cols[0]}: {' '.join(cols[1:])}")
        return " ; ".join(details)[:1500]
    except Exception:
        return ""


def get_schemes(url=BASE_URL, force_refresh=False):
    if not force_refresh and os.path.exists(RAW_CACHE_FILE):
        with open(RAW_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    res = requests.get(url, headers=HEADERS, timeout=20)
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")

    chunks = []
    for row in soup.select("table tr"):
        cols = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if len(cols) >= 2 and "Scheme" not in cols[0]:
            row_text = " | ".join(cols)
            link = row.find("a", href=True)
            if link and "scheme" in link["href"].lower():
                detail_url = urljoin(url, link["href"])
                detail_text = scrape_scheme_detail(detail_url)
                if detail_text:
                    row_text += f"\nDetails: {detail_text}"
            chunks.append(row_text)

    if not chunks:
        main_content = soup.select_one("#content, .content, main, body")
        for block in main_content.find_all(["li", "div", "p"]):
            text = block.get_text(" ", strip=True)
            if len(text) > 60 and "scheme" in text.lower():
                chunks.append(text)

    chunks = list(dict.fromkeys(chunks))
    with open(RAW_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(chunks, f, indent=2, ensure_ascii=False)
    return chunks


# ─────────────────────────────────────────────
# STEP 2: Extract Entities & Relations (Cached)
# ─────────────────────────────────────────────
def extract_chunk(chunk):
    prompt = f"""Extract Tamil Nadu government scheme entities and relations from this text.
Use entity types like: SCHEME, DEPARTMENT, BENEFICIARY, BENEFIT, ELIGIBILITY, DOCUMENT, SUBSIDY.
Use relation types like: ADMINISTERED_BY, TARGETS, PROVIDES, REQUIRES, HAS_SUBSIDY.

Return ONLY valid JSON like:
{{
  "entities": [
    {{"name": "Chief Minister's Uzhavar Pathukappu Thittam", "type": "SCHEME"}},
    {{"name": "Small and Marginal Farmers", "type": "BENEFICIARY"}}
  ],
  "relations": [
    {{"source": "Chief Minister's Uzhavar Pathukappu Thittam", "relation": "TARGETS", "target": "Small and Marginal Farmers"}}
  ]
}}

Text: {chunk}"""

    res = ai.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
        temperature=0
    )
    text = res.choices[0].message.content.strip()
    if "```" in text:
        text = text.split("```")[1].removeprefix("json").strip()
    try:
        return json.loads(text)
    except Exception:
        return {"entities": [], "relations": []}


def get_graph_data(chunks, force_refresh=False):
    if not force_refresh and os.path.exists(GRAPH_CACHE_FILE):
        with open(GRAPH_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data["entities"], data["relations"]

    all_entities, all_relations = [], []
    seen_e, seen_r = set(), set()

    for chunk in chunks:
        data = extract_chunk(chunk)
        for e in data.get("entities", []):
            if e.get("name") and e["name"] not in seen_e:
                seen_e.add(e["name"])
                all_entities.append(e)
        for r in data.get("relations", []):
            key = (r.get("source"), r.get("relation"), r.get("target"))
            if all(key) and key not in seen_r:
                seen_r.add(key)
                all_relations.append(r)

    with open(GRAPH_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {"entities": all_entities, "relations": all_relations},
            f,
            indent=2,
            ensure_ascii=False
        )
    return all_entities, all_relations


# ─────────────────────────────────────────────
# STEP 3: Connect & Initialize Neo4j Once
# ─────────────────────────────────────────────
@st.cache_resource
def init_neo4j():
    raw_uri = (os.getenv("NEO4J_URI") or "").strip().strip("'\"")
    database = (os.getenv("NEO4J_DATABASE") or "neo4j").strip().strip("'\"")
    user = (os.getenv("NEO4J_USERNAME") or os.getenv("NEO4J_USER") or database).strip().strip("'\"")
    pwd = (os.getenv("NEO4J_PASSWORD") or "").strip().strip("'\"")

    uri = raw_uri.replace("neo4j+s://", "neo4j+ssc://").replace("bolt+s://", "bolt+ssc://")
    driver = GraphDatabase.driver(uri, auth=(user, pwd))
    driver.verify_connectivity(database=database)

    # Sync graph only if database is currently empty
    with driver.session(database=database) as s:
        count = s.run("MATCH (n:Entity) RETURN count(n) AS c").single()["c"]
        if count == 0:
            chunks = get_schemes(force_refresh=False)
            entities, relations = get_graph_data(chunks, force_refresh=False)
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

    return driver, database


# ─────────────────────────────────────────────
# STEP 4: Query (GraphRAG Chatbot)
# ─────────────────────────────────────────────
STOPWORDS = {"scheme", "schemes", "tamil", "nadu", "government", "govt", "details", "what", "for", "the", "and"}

def search_graph(driver, database, question):
    res = ai.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{
            "role": "user",
            "content": (
                "Extract 3-6 individual search terms (distinctive words from scheme names, "
                "beneficiary groups, benefits, or departments — no generic words like 'scheme') "
                f'from this question as a JSON array: "{question}"'
            )
        }],
        temperature=0
    )
    text = res.choices[0].message.content.strip()
    if "```" in text:
        text = text.split("```")[1].removeprefix("json").strip()
    try:
        raw_keywords = json.loads(text)
    except Exception:
        raw_keywords = question.split()

    # Split phrases into individual meaningful tokens >= 3 chars
    tokens = []
    for kw in raw_keywords:
        for word in kw.replace("'", " ").split():
            w = word.strip(".,?!\"()").lower()
            if len(w) >= 3 and w not in STOPWORDS and w not in tokens:
                tokens.append(w)

    if not tokens:
        tokens = [w.lower() for w in question.split() if len(w) >= 3]

    results = []
    with driver.session(database=database) as s:
        # Match nodes containing any token, ranked by how many tokens match
        records = s.run("""
            MATCH (n:Entity)
            WITH n, [t IN $tokens WHERE toLower(n.name) CONTAINS t] AS matched
            WHERE size(matched) > 0
            WITH n, size(matched) AS score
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

        for rec in records:
            d = rec.data()
            info = f"{d['entity']} ({d['type']})"
            for o in d["out"]:
                if o["target"]:
                    info += f"\n  → {d['entity']} --{o['rel']}--> {o['target']}"
            for i in d["inc"]:
                if i["source"]:
                    info += f"\n  ← {i['source']} --{i['rel']}--> {d['entity']}"
            for sf in d["scheme_facts"]:
                if sf["scheme"] and sf["detail"]:
                    info += f"\n  • {sf['scheme']} --{sf['rel']}--> {sf['detail']}"
            results.append(info)

    return "\n\n".join(dict.fromkeys(results)) if results else "No matching scheme info found in the graph."

def ask_bot(driver, database, question, history):
    context = search_graph(driver, database, question)
    messages = [
        {
            "role": "system",
            "content": (
                "You are a helpful Tamil Nadu Government Schemes assistant. "
                "Answer based ONLY on the provided Knowledge Graph context. "
                "If the context lacks the answer, say you don't have details for that scheme."
            )
        }
    ]
    messages.extend(history[-4:])
    messages.append({
        "role": "user",
        "content": f"Knowledge Graph Context:\n{context}\n\nQuestion: {question}"
    })

    res = ai.chat.completions.create(
        model="gpt-4o-mini",
        messages=messages,
        temperature=0.2
    )
    return res.choices[0].message.content, context


# ─────────────────────────────────────────────
# STEP 5: Streamlit Browser UI
# ─────────────────────────────────────────────
st.set_page_config(page_title="TN Govt Schemes Assistant", page_icon="🏛️")
st.title("🏛️ Tamil Nadu Government Schemes Chatbot")
st.caption("Powered by Neo4j Knowledge Graph + OpenAI")

driver, database_name = init_neo4j()

with st.sidebar:
    st.subheader("Controls")
    if st.button("Clear Chat"):
        st.session_state.messages = []
        st.rerun()
    if st.button("Re-sync Graph to Neo4j"):
        with st.spinner("Re-uploading graph to Neo4j..."):
            chunks = get_schemes(force_refresh=False)
            entities, relations = get_graph_data(chunks, force_refresh=False)
            with driver.session(database=database_name) as s:
                s.run("MATCH (n) DETACH DELETE n")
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
        st.success(f"Synced {len(entities)} entities and {len(relations)} relations!")

if "messages" not in st.session_state:
    st.session_state.messages = []

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])

if prompt := st.chat_input("Ask about a Tamil Nadu government scheme..."):
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        with st.spinner("Searching knowledge graph..."):
            reply, graph_context = ask_bot(driver, database_name, prompt, st.session_state.messages[:-1])
        st.markdown(reply)
        with st.expander("View retrieved Knowledge Graph context"):
            st.text(graph_context)

    st.session_state.messages.append({"role": "assistant", "content": reply})
