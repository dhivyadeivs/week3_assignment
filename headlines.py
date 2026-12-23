import requests
from bs4 import BeautifulSoup

URL = "https://www.bbc.com/news"
HEADERS = {"User-Agent": "Mozilla/5.0"}


def get_top_headlines(url: str, limit: int = 5) -> list[str]:
    response = requests.get(url, headers=HEADERS, timeout=10)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    elements = soup.select('[data-testid="card-headline"]')

    headlines = []
    seen = set()

    for el in elements:
        # Collapse newlines, tabs, and extra spaces into single spaces
        text = " ".join(el.get_text().split())

        if not text or text in seen:
            continue

        seen.add(text)
        headlines.append(text)

        if len(headlines) == limit:
            break

    return headlines


if __name__ == "__main__":
    top_headlines = get_top_headlines(URL, limit=5)

    for i, headline in enumerate(top_headlines, start=1):
        print(f"{i}. {headline}")
