import os
import certifi

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

from dotenv import load_dotenv
from neo4j import GraphDatabase

load_dotenv(override=True)
uri = (os.getenv("NEO4J_URI") or "").strip()
user = (os.getenv("NEO4J_USERNAME") or "").strip()
pwd = (os.getenv("NEO4J_PASSWORD") or "").strip()

with GraphDatabase.driver(uri, auth=(user, pwd)) as driver:
    # Query the 'system' database to list all available databases in your Aura instance
    records, _, _ = driver.execute_query("SHOW DATABASES", database_="system")
    for r in records:
        print(f"Name: {r['name']} | Default: {r['default']} | Status: {r['currentStatus']}")
