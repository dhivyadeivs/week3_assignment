import csv
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

URL = "https://www.bbc.com/news"
OUTPUT_FILE = "bbc_headlines.csv"
HEADERS = {"User-Agent": "Mozilla/5.0"}


def get_top_headlines(url: str, limit: int = 5) -> list[dict[str, str]]:
    response = requests.get(url, headers=HEADERS, timeout=10)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    elements = soup.select('[data-testid="card-headline"]')

    results = []
    seen = set()

    for el in elements:
        # Collapses newlines, tabs, \r, and double spaces into single spaces
        text = " ".join(el.get_text().split())
      
        if not text or text in seen:
            continue

        # BBC generally wraps the headline element inside an <a> tag
        link_tag = el.find_parent("a", href=True) or el.find("a", href=True)
        if not link_tag:
            continue

        full_url = urljoin(url, link_tag["href"])

        seen.add(text)
        results.append({"headline": text, "url": full_url})

        if len(results) == limit:
            break

    return results


def save_to_csv(rows: list[dict[str, str]], filename: str) -> None:
    with open(filename, mode="w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=["headline", "url"])
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    headlines = get_top_headlines(URL, limit=5)
    save_to_csv(headlines, OUTPUT_FILE)

    for i, item in enumerate(headlines, start=1):
        print(f"{i}. {item['headline']} ")
    print(f"Saved {len(headlines)} headlines to {OUTPUT_FILE}")
