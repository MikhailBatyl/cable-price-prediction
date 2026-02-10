"""
Парсер товаров Ozon с обходом антибота.
- Поиск по запросу ИЛИ загрузка кодов товаров из файла.
- Парсинг карточки через BeautifulSoup + page_source.
"""
import time
import re
from pathlib import Path
from typing import Dict, List
from urllib.parse import quote, urlparse

import pandas as pd
import undetected_chromedriver as uc
from bs4 import BeautifulSoup
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


BASE_URL = "https://www.ozon.ru"
OUTPUT_CSV = "ozon_products.csv"
CODES_FILE = "codex2.txt"  # файл с кодами товаров (один код на строку), как в вашем примере

# Окно браузера будет видимым: headless часто распознаётся антиботом
HEADLESS = False

# Паузы (секунды): выдача Ozon подгружается динамически, нужны большие задержки
DELAY_AFTER_LOAD = 5
DELAY_BETWEEN_PRODUCTS = 2


def _clean(text: str | None) -> str:
    if not text:
        return ""
    return text.replace("\u00a0", " ").strip()


def _dismiss_cookie_banner(driver: WebDriver) -> None:
    """Закрывает баннер про куки, если он есть (чтобы не мешал поиску ссылок)."""
    try:
        btn = driver.find_element(
            By.XPATH,
            '//button[contains(text(), "OK") or contains(text(), "ОК") or contains(text(), "Принять")]'
        )
        if btn and btn.is_displayed():
            btn.click()
            time.sleep(1)
    except Exception:
        pass


def collect_product_links(
    driver: WebDriver,
    query: str,
    pages: int = 2,
    max_items: int = 15,
) -> List[str]:
    """
    Открывает страницу поиска Ozon и собирает ссылки на карточки товаров.
    """
    links: List[str] = []
    encoded_query = quote(query, safe="")
    search_url = f"{BASE_URL}/search/?text={encoded_query}"

    for page_index in range(pages):
        url = search_url if page_index == 0 else f"{search_url}&page={page_index + 1}"
        driver.get(url)
        time.sleep(DELAY_AFTER_LOAD)

        _dismiss_cookie_banner(driver)
        time.sleep(1)

        # Прокрутка вниз, чтобы подгрузились карточки товаров (ленивая загрузка)
        try:
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight / 2);")
            time.sleep(2)
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(4)
        except Exception:
            pass

        # Ждём появления хотя бы одной ссылки на товар (выдача подгружается динамически)
        try:
            WebDriverWait(driver, 15).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, 'a[href*="/product/"]'))
            )
        except Exception:
            pass
        time.sleep(2)

        # Собираем все ссылки со страницы через JS (как в ozon_debug_links.txt)
        raw_hrefs: List[str] = []
        for attempt in range(2):
            try:
                all_hrefs = driver.execute_script(
                    "return Array.from(document.querySelectorAll('a[href]')).map(a => a.href);"
                )
                if all_hrefs is None:
                    all_hrefs = []
                for h in all_hrefs:
                    if not h or "/reviews" in h:
                        continue
                    if "/product/" in h and "ozon.ru" in h:
                        raw_hrefs.append(h.split("?")[0])
                if raw_hrefs:
                    break
            except Exception:
                pass
            if attempt == 0:
                time.sleep(3)

        # Дубликаты убираем, оставляем только уникальные URL карточек товаров
        seen: set[str] = set()
        for href in raw_hrefs:
            try:
                if not href or href in seen:
                    continue
                parsed = urlparse(href)
                path = (parsed.path or "").rstrip("/")
                if "/product/" not in path:
                    continue
                base = f"{parsed.scheme}://{parsed.netloc}{path}"
                if base in seen:
                    continue
                seen.add(base)
                links.append(base)
                if len(links) >= max_items:
                    return links
            except Exception:
                continue

    return links


def parse_product_page(driver: WebDriver, url: str) -> Dict[str, str]:
    """
    Переходит на страницу товара, получает page_source и парсит через BeautifulSoup
    (как в вашем рабочем коде: название h1, цены по data-widget/классам, рейтинг, отзывы).
    """
    result: Dict[str, str] = {
        "url": url,
        "article": "",  # артикул Ozon из конца URL
        "title": "",
        "price_rub": "",
        "rating": "",
        "reviews_count": "",
        "seller": "",   # название магазина-продавца
    }
    try:
        # артикул из URL: .../product/123456789/ -> "123456789"
        try:
            path = urlparse(url).path.rstrip("/")
            result["article"] = path.split("/")[-1]
        except Exception:
            pass

        driver.get(url)
        time.sleep(4)
        page_source = driver.page_source
        soup = BeautifulSoup(page_source, "html.parser")

        # --- РЕЙТИНГ И ОТЗЫВЫ ---
        # Вёрстка Ozon часто меняется, поэтому опираемся на data-widget,
        # а не на конкретные классы.
        try:
            rating_block = None
            # Основной виджет около заголовка товара
            for widget_name in ("webSingleProductScore", "webReviewProductScore"):
                rating_block = soup.find("div", {"data-widget": widget_name})
                if rating_block:
                    break

            if rating_block:
                txt = _clean(rating_block.get_text(" ", strip=True))
                # Ищем все числовые фрагменты (рейтинг и кол-во отзывов)
                num_tokens = re.findall(r"\d[\d\s\u00a0]*[.,]?\d*", txt)

                for token in num_tokens:
                    cleaned = _clean(token)
                    normalized = cleaned.replace(" ", "").replace("\u00a0", "")
                    if not normalized:
                        continue

                    # Десятичное число — кандидат в рейтинг
                    if any(ch in normalized for ch in ",."):
                        if not result["rating"]:
                            try:
                                val = float(normalized.replace(",", "."))
                                if 0 <= val <= 5:
                                    # сохраняем в виде "4,9"
                                    result["rating"] = (
                                        f"{val:.1f}".rstrip("0").rstrip(".").replace(".", ",")
                                    )
                            except Exception:
                                continue
                    else:
                        # Целое число — кандидат в кол-во отзывов
                        if not result["reviews_count"]:
                            result["reviews_count"] = cleaned
        except Exception:
            pass

        # Название (h1 или data-widget="webProductHeading")
        name_el = soup.find("h1")
        if not name_el:
            heading_block = soup.find("div", {"data-widget": "webProductHeading"})
            if heading_block:
                name_el = heading_block.find("h1") or heading_block
        if name_el:
            result["title"] = _clean(name_el.get_text(strip=True)).replace('"', "&quot;")

        # Цены: блок data-widget="webPrice" или классы как в вашем коде
        discount_price = ""
        try:
            no_bank = soup.find(
                "span",
                class_="pdp_hb1 tsBody400Small",
                string=lambda s: s and "без Ozon Банка" in s,
            )
            if no_bank:
                prev = no_bank.find_previous("span", class_="pdp_h1b tsHeadline500Medium")
                if prev:
                    discount_price = _clean(prev.get_text(strip=True))
        except Exception:
            pass
        if not discount_price:
            try:
                bank_span = soup.find(
                    "span",
                    class_=lambda c: c and "pdp_bg7" in c and "pdp_g5b" in c,
                    string=lambda s: s and "Ozon Банком" in s,
                )
                if bank_span:
                    prev = bank_span.find_previous("span", class_="tsHeadline600Large")
                    if prev:
                        discount_price = _clean(prev.get_text(strip=True))
            except Exception:
                pass
        if not discount_price:
            try:
                price_widget = soup.find("div", {"data-widget": "webPrice"})
                if price_widget:
                    for span in price_widget.find_all("span"):
                        t = _clean(span.get_text(strip=True))
                        if t and "₽" in t and len(t) < 50:
                            discount_price = t
                            break
            except Exception:
                pass
        if not discount_price:
            for span in soup.find_all("span", string=lambda s: s and "₽" in str(s)):
                t = _clean(span.get_text(strip=True))
                if t and len(t) < 50:
                    discount_price = t
                    break
        # Очистка цены: оставляем только часть до знака рубля + сам символ
        if discount_price and "₽" in discount_price:
            num_part = discount_price.split("₽")[0].strip()
            discount_price = f"{num_part} ₽"
        result["price_rub"] = discount_price

        # Дополнительный fallback: рейтинг только в aria-label на иконке звёзд
        if not result["rating"]:
            try:
                star_span = soup.find("span", {"aria-label": lambda a: a and "из 5" in a})
                if star_span:
                    # aria-label типа "Рейтинг 4,8 из 5"
                    label = star_span.get("aria-label") or ""
                    for token in label.replace(",", ".").split():
                        if any(ch.isdigit() for ch in token) and len(token) <= 4:
                            result["rating"] = token.replace(".", ",")
                            break
            except Exception:
                pass
        # Название магазина продавца
        try:
            seller_block = soup.find(
                "div",
                class_=lambda c: c and "b35_3_20-a9" in c,
            )
            if seller_block:
                name_span = seller_block.find(
                    "span",
                    class_=lambda c: c and "b35_3_20-b6" in c,
                )
                if name_span:
                    result["seller"] = _clean(name_span.get_text(strip=True))
        except Exception:
            pass
        # Если не удалось вытащить рейтинг — сохраняем HTML для отладки блока рейтинга
        if not result["rating"]:
            try:
                debug_dir = Path("debug_pages")
                debug_dir.mkdir(exist_ok=True)
                article = result.get("article") or "no_article"
                debug_path = debug_dir / f"debug_{article}.html"
                with debug_path.open("w", encoding="utf-8") as f:
                    f.write(page_source)
            except Exception:
                pass
    except Exception:
        pass
    return result


def get_product_urls_from_codes_file(path: str | Path) -> List[str]:
    """Загружает коды товаров из файла (один код на строку) и возвращает список URL карточек."""
    path = Path(path)
    if not path.exists():
        return []
    urls = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            code = line.strip()
            if code:
                urls.append(f"{BASE_URL}/product/{code}/")
    return urls


def scrape_ozon(
    query: str,
    pages: int = 2,
    max_items: int = 15,
    codes_file: str | None = None,
) -> pd.DataFrame:
    """
    1. Запускает Chrome через undetected-chromedriver.
    2. Ссылки: из файла кодов (если передан) ИЛИ из поиска по запросу.
    3. Парсит каждую карточку через BeautifulSoup (page_source).
    4. Возвращает DataFrame.
    """
    # Сначала пробуем загрузить URL из файла с кодами (как в вашем примере)
    links: List[str] = []
    if codes_file:
        links = get_product_urls_from_codes_file(codes_file)
        if links:
            links = links[:max_items]
    if not links and Path(CODES_FILE).exists():
        links = get_product_urls_from_codes_file(CODES_FILE)
        if links:
            links = links[:max_items]
            print(f"Загружено {len(links)} URL из файла {CODES_FILE}")

    options = uc.ChromeOptions()
    if HEADLESS:
        options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--lang=ru-RU")

    # Совпадение версии Chrome и ChromeDriver: укажите мажорную версию вашего Chrome
    # (Справка → О браузере Google Chrome). Сейчас: 144. После обновления Chrome смените на 145 и т.д.
    driver: WebDriver | None = None
    results: List[Dict[str, str]] = []

    try:
        driver = uc.Chrome(options=options, version_main=144)
        driver.implicitly_wait(10)
        if not links:
            links = collect_product_links(
                driver=driver,
                query=query,
                pages=pages,
                max_items=max_items,
            )

        if not links:
            # Даём странице время дорисоваться, затем получаем все ссылки (как в ozon_debug_links.txt)
            all_links = []
            for _ in range(2):
                time.sleep(4 if not all_links else 2)
                try:
                    raw = driver.execute_script(
                        "return Array.from(document.querySelectorAll('a[href]')).map(a => a.href);"
                    )
                    if raw:
                        all_links = raw
                        break
                except Exception:
                    pass
            if all_links is None:
                all_links = []
            # Сохраняем в отладочный файл
            try:
                driver.save_screenshot("ozon_debug_page.png")
                with open("ozon_debug_links.txt", "w", encoding="utf-8") as f:
                    f.write("\n".join(all_links[:200]) if all_links else "")
            except Exception:
                pass
            # Фильтруем ссылки на товары из того же списка
            seen_urls: set[str] = set()
            for h in all_links:
                if len(links) >= max_items:
                    break
                if not h or "/reviews" in h:
                    continue
                if "/product/" in h and "ozon.ru" in h:
                    base = h.split("?")[0]
                    parsed = urlparse(base)
                    path = (parsed.path or "").rstrip("/")
                    if "/product/" in path and base not in seen_urls:
                        seen_urls.add(base)
                        links.append(base)
            if not links:
                print("Сохранён скриншот: ozon_debug_page.png, ссылки: ozon_debug_links.txt")
                print(
                    "Ссылки на товары не найдены. Возможные причины: "
                    "антибот/капча, изменилась вёрстка Ozon. "
                    "Убедитесь, что VPN выключен и браузер не закрывали во время работы."
                )
        if links:
            print(f"Найдено ссылок на товары: {len(links)}")
            for i, url in enumerate(links, 1):
                try:
                    print(f"  Парсинг {i}/{len(links)}: {url[:60]}...")
                    results.append(parse_product_page(driver, url))
                except Exception as e:
                    print(f"  Ошибка при парсинге {url[:50]}...: {e}")
                    results.append({"url": url, "title": "", "price_rub": "", "rating": "", "reviews_count": ""})

        return pd.DataFrame(results)
    except Exception as e:
        print(f"Ошибка при сборе данных: {e}")
        return pd.DataFrame(results)
    finally:
        try:
            if driver is not None:
                driver.quit()
        except OSError:
            pass
        except Exception:
            pass


def main() -> None:
    codes_file = CODES_FILE

    if not Path(codes_file).exists():
        print(f"Файл с кодами не найден: {codes_file}")
        return

    df = pd.DataFrame()
    try:
        print(f"Используем коды из файла: {codes_file}")
        print("Запуск браузера (undetected Chrome)... Не закрывайте окно до окончания.")
        df = scrape_ozon(
            query="",
            pages=1,
            max_items=1000,
            codes_file=codes_file,
        )
    except Exception as e:
        print(f"Ошибка: {e}")
    finally:
        try:
            # Формируем итоговую таблицу с нужными колонками
            cols = ["article", "title", "price_rub", "rating", "reviews_count", "seller", "url"]
            existing = [c for c in cols if c in df.columns]
            if existing:
                df = df.reindex(columns=existing)
            df.to_csv(OUTPUT_CSV, index=False, sep=";", encoding="utf-8-sig")
            print(f"\nГотово. Сохранено {len(df)} строк в {OUTPUT_CSV}")
        except Exception as e:
            print(f"Не удалось сохранить CSV: {e}")


if __name__ == "__main__":
    main()
